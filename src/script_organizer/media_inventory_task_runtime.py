from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from typing import Any, Callable, Iterable
from uuid import uuid4

from .media_identity import DeviceMediaStore, MediaScanCancelled, media_id_for_path, provisional_media_id
from .media_reader import infer_camera_label
from .media_role_store import MediaRoleStore
from .resource_scheduler import ResourceCancelled

_INSTALLED = False
_TASK_TYPE = "media_inventory_scan"
_MAX_INVENTORY_FILES = 12000


def _scan_cancellation_reader(read_state: Callable[[], bool]) -> Callable[[], bool]:
    """Bound task-history disk reads in per-file loops to a 100 ms cadence."""
    next_read = 0.0
    value = False

    def cancelled() -> bool:
        nonlocal next_read, value
        now = monotonic()
        if now >= next_read:
            value = bool(read_state())
            next_read = now + 0.1
        return value

    return cancelled


class InventorySnapshotPublishError(RuntimeError):
    """The device state committed but its read-model snapshot did not publish."""


class InventoryProjectionCancelled(MediaScanCancelled):
    """Binding commit finished; the read-model projection was interrupted."""

    def __init__(self, considered: int, rows_built: int):
        super().__init__("素材绑定已提交，但预览索引未发布")
        self.considered = considered
        self.rows_built = rows_built


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_json(path: Path, payload: object, *, before_publish=None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        if before_publish is not None:
            before_publish()
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _scope_key(workspace_id: str, project_id: str) -> str:
    raw = f"{workspace_id}\0{project_id}".encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:24]


def _snapshot_path(device: DeviceMediaStore, workspace_id: str, project_id: str) -> Path:
    return device.path.parent / "media-inventory" / f"{_scope_key(workspace_id, project_id)}.json"


def _request_path(device: DeviceMediaStore, request_id: str) -> Path:
    safe = "".join(char for char in request_id if char.isalnum() or char in {"-", "_"})[:80]
    if not safe:
        raise ValueError("media inventory request_id 无效")
    return device.path.parent / "media-inventory-requests" / f"{safe}.json"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _dimension_stdout(command, cancelled):
    if cancelled is None:
        return subprocess.run(command, capture_output=True, text=True, timeout=12, check=True).stdout
    DeviceMediaStore._check_cancelled(cancelled)
    child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    deadline = monotonic() + 12
    try:
        while True:
            DeviceMediaStore._check_cancelled(cancelled)
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, 12)
            try:
                stdout, _ = child.communicate(timeout=min(0.1, remaining))
            except subprocess.TimeoutExpired:
                continue
            DeviceMediaStore._check_cancelled(cancelled)
            if child.returncode != 0:
                raise subprocess.CalledProcessError(child.returncode, command)
            return stdout
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate()


def _probe_dimensions(path_text: str, *, cancelled=None) -> dict[str, int]:
    """Bounded, best-effort preview dimensions; cancellation is not a probe miss."""
    try:
        command = ["ffprobe", "-v", "error", "-select_streams", "v:0",
                   "-show_entries", "stream=width,height", "-of", "json", path_text]
        payload = json.loads(_dimension_stdout(command, cancelled))
        if not isinstance(payload, dict):
            return {}
        streams = payload.get("streams", [])
        if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
            return {}
        width = int(streams[0].get("width") or 0)
        height = int(streams[0].get("height") or 0)
    except (OSError, TypeError, ValueError, OverflowError, json.JSONDecodeError, subprocess.SubprocessError):
        return {}
    return {"width": width, "height": height} if width > 0 and height > 0 else {}


def _write_inventory_snapshot(
    device: DeviceMediaStore,
    workspace_id: str,
    project_id: str,
    roots: Iterable[str],
    *,
    media_rows: Iterable[tuple[str, str]] | None = None,
    media_files: Iterable[Path] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    root_values = [str(Path(value).expanduser()) for value in roots if str(value)]
    candidates: list[tuple[str, str]] = []
    source_count = 0
    rows: list[dict[str, Any]] = []

    def check():
        if cancelled is not None and cancelled():
            raise InventoryProjectionCancelled(source_count, len(rows))
        return False

    if media_rows is not None:
        candidates = [(str(media_id), str(path)) for media_id, path in media_rows if str(media_id)]
        source_count = len(candidates)
    else:
        files = list(media_files) if media_files is not None else device._media_files(root_values)
        source_count = len(files)
        for path in files[:_MAX_INVENTORY_FILES]:
            check()
            media_id = media_id_for_path(path)
            if media_id:
                candidates.append((media_id, str(path)))

    seen_media: set[str] = set()
    for media_id, path_text in candidates[:_MAX_INVENTORY_FILES]:
        check()
        if not media_id or media_id in seen_media:
            continue
        seen_media.add(media_id)
        row: dict[str, Any] = {"media_id": media_id, "path": path_text}
        if Path(path_text).is_file():
            row.update(_probe_dimensions(path_text, cancelled=check) if cancelled is not None else _probe_dimensions(path_text))
        rows.append(row)
    payload = {
        "version": 2,
        "workspace_id": workspace_id,
        "project_id": project_id,
        "updated_at": _now(),
        "roots": root_values,
        "items": rows,
        "truncated": source_count > _MAX_INVENTORY_FILES,
    }
    _atomic_json(_snapshot_path(device, workspace_id, project_id), payload, before_publish=check)
    return payload


def _write_inventory_snapshot_or_invalidate(
    device: DeviceMediaStore,
    workspace_id: str,
    project_id: str,
    roots: Iterable[str],
    *,
    media_rows: Iterable[tuple[str, str]] | None = None,
    media_files: Iterable[Path] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Publish a snapshot or remove the previous one on write failure.

    DeviceMediaStore commits bindings/roots before the inventory projection is
    written. Keeping an older snapshot after a failed write would make the
    read model report stale media as current. Removing it makes the failure
    fail-closed: ``inventory_payload`` reports ``scan_required`` until a
    durable snapshot is successfully rebuilt.
    """
    path = _snapshot_path(device, workspace_id, project_id)
    try:
        return _write_inventory_snapshot(
            device,
            workspace_id,
            project_id,
            roots,
            media_rows=media_rows,
            media_files=media_files,
            cancelled=cancelled,
        )
    except Exception as error:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        if isinstance(error, InventoryProjectionCancelled):
            raise
        raise InventorySnapshotPublishError(
            "素材绑定已提交，但 inventory 快照发布失败；请重新扫描"
        ) from error


def _read_inventory_snapshot(
    device: DeviceMediaStore,
    workspace_id: str,
    project_id: str,
) -> dict[str, Any]:
    payload = _read_json(_snapshot_path(device, workspace_id, project_id))
    if payload.get("workspace_id") != workspace_id or payload.get("project_id") != project_id:
        return {}
    return payload


def _indexed_rows(project: Any) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}

    def add(row: object) -> None:
        if not isinstance(row, dict):
            return
        media_id = str(row.get("media_id", "") or "")
        if not media_id:
            return
        clip_id = str(row.get("clip_id", "") or "")[:200]
        existing = result.get(media_id)
        if existing is not None:
            if clip_id and not existing.get("clip_id"):
                existing["clip_id"] = clip_id
            return
        source = str(row.get("source_media_path", "") or row.get("media_path", "") or "")
        # duration 是素材库列表行的决策字段；material_index 已有扫描期秒数，直接投影。
        raw_duration = row.get("duration")
        try:
            duration = round(float(raw_duration), 2) if raw_duration is not None else None
        except (TypeError, ValueError):
            duration = None
        result[media_id] = {
            "media_id": media_id,
            "clip_id": clip_id,
            "display_name": (Path(source).name or str(row.get("name", "") or media_id))[:300],
            "inferred_camera": str(row.get("camera", "") or "")[:40],
            "duration_seconds": duration if duration is not None and duration > 0 else None,
        }

    # ProjectService resolves /media/{clip_id} from material_index.clips, so
    # prefer the canonical top-level clip row before group members. clip_id is
    # an opaque project identity: it authorizes no path access by itself.
    for clip in project.index.get("clips", []):
        add(clip)
    for group in project.index.get("groups", []):
        if not isinstance(group, dict):
            continue
        for member in group.get("members", []):
            add(member)
    return result


def _safe_role(value: object) -> dict[str, Any]:
    raw = value if isinstance(value, dict) else {}
    if not raw:
        return {}
    return {
        "media_id": str(raw.get("media_id", "") or ""),
        "display_name": str(raw.get("display_name", "") or "")[:300],
        "camera_override": str(raw.get("camera_override", "") or "")[:40],
        "source_role": str(raw.get("source_role", "sync_camera") or "sync_camera")[:40],
        "role_label": str(raw.get("role_label", "") or "")[:80],
        "sync_policy": str(raw.get("sync_policy", "auto") or "auto")[:40],
        "scene_id": str(raw.get("scene_id", "") or "")[:160],
        "note": str(raw.get("note", "") or "")[:1200],
        "actor": str(raw.get("actor", "") or "")[:80],
        "updated_at": str(raw.get("updated_at", "") or "")[:80],
    }


def inventory_payload(project: Any, device: DeviceMediaStore, roles: MediaRoleStore) -> dict[str, Any]:
    """Return a path-free inventory projection without touching media bytes."""

    reload_if_changed = getattr(project, "reload_if_changed", None)
    if callable(reload_if_changed):
        reload_if_changed()
    workspace_id = str(getattr(project, "workspace_id", "") or "")
    project_id = str(project.project_id)
    device_state = device.project_snapshot(workspace_id, project_id)
    snapshot = _read_inventory_snapshot(device, workspace_id, project_id)
    current_roots = [str(value) for value in device_state.get("roots", []) if str(value)]
    cached_roots = [str(value) for value in snapshot.get("roots", []) if str(value)]
    scan_required = not snapshot or sorted(current_roots) != sorted(cached_roots)

    indexed = _indexed_rows(project)
    saved = roles.load()
    labels = saved.get("media", {}) if isinstance(saved.get("media"), dict) else {}
    rows_by_id: dict[str, dict[str, Any]] = {}

    snapshot_rows = [
        raw for raw in snapshot.get("items", [])
        if isinstance(snapshot.get("items"), list) and isinstance(raw, dict)
    ]
    provisional_snapshot_rows: defaultdict[str, list[str]] = defaultdict(list)
    for raw in snapshot_rows:
        path_text = str(raw.get("path", "") or "")
        if path_text:
            provisional_snapshot_rows[provisional_media_id(path_text)].append(str(raw.get("media_id", "") or ""))
    unique_provisional_media = {
        key: values[0]
        for key, values in provisional_snapshot_rows.items()
        if key and len(values) == 1 and values[0]
    }
    joined_index_ids: set[str] = set()

    for raw in snapshot_rows:
        if not isinstance(raw, dict):
            continue
        media_id = str(raw.get("media_id", "") or "")
        path_text = str(raw.get("path", "") or "")
        if not media_id:
            continue
        path = Path(path_text)
        # 快照行带扫描期内容哈希 M_；索引在文件迁移后可能只有文件名派生的 MP_
        # （与扫描候选同一启发式）。直接 ID 未命中时按 provisional 文件名 ID
        # 二次查找，让行级 clip_id/时长/Take 连接对迁移项目继续可用。
        # 纯字符串哈希，读路径仍然不触碰媒体字节。
        indexed_row = indexed.get(media_id, {})
        provisional_key = provisional_media_id(path_text) if path_text else ""
        if not indexed_row and unique_provisional_media.get(provisional_key) == media_id:
            indexed_row = indexed.get(provisional_key, {})
            if indexed_row:
                joined_index_ids.add(provisional_key)
        # 扫描期 ffprobe 采样（快照 version 2 行）；缺席即未采样，前端显示为空。
        # The inventory snapshot is the authoritative device binding view.
        # During legacy migration the joined index row can still carry an
        # MP_ provisional id while the snapshot is keyed by the canonical M_
        # content id. Prefer the snapshot id whenever it has a binding; only
        # fall back to the legacy index id for old snapshots that have no
        # binding under their visible id.
        state_media_id = media_id
        bindings = device_state.get("bindings", {}) if isinstance(device_state, dict) else {}
        indexed_media_id = str(indexed_row.get("media_id", "") or "")
        if (
            indexed_media_id
            and indexed_media_id != media_id
            and isinstance(bindings, dict)
            and media_id not in bindings
            and indexed_media_id in bindings
        ):
            state_media_id = indexed_media_id
        rows_by_id[media_id] = {
            "media_id": media_id,
            "clip_id": indexed_row.get("clip_id", ""),
            "display_name": (path.name or indexed_row.get("display_name") or media_id)[:300],
            "folder_label": path.parent.name[:120] if path_text else "",
            "inferred_camera": (
                indexed_row.get("inferred_camera")
                or infer_camera_label(
                    path,
                    project.config.camera_patterns,
                    media_roots=current_roots,
                )
                if path_text
                else indexed_row.get("inferred_camera", "")
            ),
            "duration_seconds": indexed_row.get("duration_seconds"),
            "width": raw.get("width"),
            "height": raw.get("height"),
            # A migrated project can have a scan snapshot keyed by content M_
            # while its old index is keyed by a confirmed filename MP_. Use
            # the identity that owns the device binding for the state lookup;
            # the visible row itself remains keyed by the canonical snapshot
            # media_id and is emitted only once.
            "state": device.state_from_snapshot(device_state, {"media_id": state_media_id, "media_path": path_text}),
            "indexed": media_id in indexed or bool(indexed_row),
            "label": _safe_role(labels.get(media_id)),
        }

    for media_id, indexed_row in indexed.items():
        if media_id in joined_index_ids:
            continue
        rows_by_id.setdefault(
            media_id,
            {
                "media_id": media_id,
                "clip_id": indexed_row.get("clip_id", ""),
                "display_name": indexed_row.get("display_name", media_id),
                "folder_label": "",
                "inferred_camera": indexed_row.get("inferred_camera", ""),
                "duration_seconds": indexed_row.get("duration_seconds"),
                "state": device.state_from_snapshot(device_state, {"media_id": media_id}),
                "indexed": True,
                "label": _safe_role(labels.get(media_id)),
            },
        )

    for media_id, raw_role in labels.items():
        key = str(media_id)
        if key in rows_by_id or not isinstance(raw_role, dict):
            continue
        role = _safe_role(raw_role)
        rows_by_id[key] = {
            "media_id": key,
            "clip_id": indexed.get(key, {}).get("clip_id", ""),
            "display_name": str(role.get("display_name", "") or key)[:300],
            "folder_label": "",
            "inferred_camera": "",
            "duration_seconds": indexed.get(key, {}).get("duration_seconds"),
            "state": device.state_from_snapshot(device_state, {"media_id": key}),
            "indexed": key in indexed,
            "label": role,
        }

    rows = list(rows_by_id.values())
    rows.sort(
        key=lambda row: (
            0 if row["label"] else 1,
            0 if not row["indexed"] else 1,
            str(row["display_name"]).casefold(),
            str(row["media_id"]),
        )
    )
    auxiliary = sum(
        1
        for row in rows
        if (
            str(row["label"].get("source_role", "") or "") not in {"", "sync_camera"}
            or str(row["label"].get("sync_policy", "") or "") == "exclude"
        )
    )
    return {
        "contract": "media_inventory.v1",
        "project_id": project_id,
        "role_revision": int(saved.get("revision", 0) or 0),
        "inventory_updated_at": str(snapshot.get("updated_at", "") or ""),
        "scan_required": bool(scan_required),
        "summary": {
            "files": len(rows),
            "indexed": sum(1 for row in rows if row["indexed"]),
            "unindexed": sum(1 for row in rows if not row["indexed"]),
            "labeled": sum(1 for row in rows if row["label"]),
            "auxiliary": auxiliary,
        },
        "items": rows,
        "semantics": {
            "paths_exposed": False,
            "device_local_scan": True,
            "read_path_scans_media": False,
            "snapshot_rebuildable": True,
            "media_id_shared_identity": True,
            "clip_id_is_opaque_playback_identity": True,
            "unindexed_media_may_be_labeled": True,
            "camera_override_is_shared_human_fact": True,
            "auxiliary_without_timecode_or_audio_is_valid": True,
        },
    }


_BOUND_INVENTORY_PAYLOAD = inventory_payload


def _store_scan_request(
    device: DeviceMediaStore,
    *,
    workspace_id: str,
    project_id: str,
    roots: list[str],
    replace: bool,
) -> str:
    request_id = uuid4().hex
    _atomic_json(
        _request_path(device, request_id),
        {
            "version": 1,
            "request_id": request_id,
            "workspace_id": workspace_id,
            "project_id": project_id,
            "roots": roots,
            "replace": bool(replace),
            "created_at": _now(),
        },
    )
    return request_id


def _load_scan_request(device: DeviceMediaStore, request_id: str) -> dict[str, Any]:
    payload = _read_json(_request_path(device, request_id))
    if payload.get("request_id") != request_id:
        raise ValueError("素材扫描请求不存在或已失效")
    return payload


def _media_index_ready(config: Any) -> bool:
    """A media-directory scan is meaningful only after sync published an index."""
    if not bool(getattr(config, "is_media_directory", False)):
        return True
    index = _read_json(Path(config.output_dir) / "material_index.json")
    return bool(index.get("clips") or index.get("groups"))


def _safe_task_result(summary: object, inventory: dict[str, Any]) -> dict[str, Any]:
    raw = summary if isinstance(summary, dict) else {}
    scan = raw.get("scan", {}) if isinstance(raw.get("scan"), dict) else {}
    return {
        "device_local": True,
        "paths_exposed": False,
        "files_seen": int(scan.get("files_seen", 0) or inventory.get("summary", {}).get("files", 0) or 0),
        "resolved": int(raw.get("resolved", 0) or 0),
        "missing": int(raw.get("missing", 0) or 0),
        "pending_analysis": bool(raw.get("pending_analysis", False)),
        "inventory_updated_at": str(inventory.get("inventory_updated_at", "") or ""),
    }


def install_media_inventory_task_runtime() -> None:
    """Make media-directory enumeration durable and keep inventory GET read-only."""

    global _INSTALLED
    if _INSTALLED:
        return

    from . import tasks as task_runtime, web_server
    from .desktop_runtime import _current_service, _normalize_roots, _workspace_id

    original_scan = DeviceMediaStore.scan
    original_probe = DeviceMediaStore.probe_roots
    original_remove_project = DeviceMediaStore.remove_project
    original_task_run = task_runtime.TaskManager._run
    original_make_handler = web_server.make_handler

    def scan_with_snapshot(
        store: DeviceMediaStore,
        workspace_id: str,
        project_id: str,
        index: dict[str, Any],
        roots: Iterable[str],
        *,
        media_rows: list[tuple[str, str]] | None = None,
        replace: bool = False,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        captured_rows: list[tuple[str, str]] = []
        summary = original_scan(
            store,
            workspace_id,
            project_id,
            index,
            roots,
            media_rows=captured_rows,
            replace=replace,
            cancelled=cancelled,
        )
        if media_rows is not None:
            media_rows.extend(captured_rows)
        state = store.project_snapshot(workspace_id, project_id)
        _write_inventory_snapshot_or_invalidate(
            store,
            workspace_id,
            project_id,
            state.get("roots", []),
            media_rows=captured_rows,
            cancelled=cancelled,
        )
        return summary

    def probe_with_snapshot(
        store: DeviceMediaStore,
        workspace_id: str,
        project_id: str,
        roots: Iterable[str],
        *,
        media_files: list[Path] | None = None,
        replace: bool = False,
        cancelled: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        captured_files: list[Path] = []
        summary = original_probe(
            store,
            workspace_id,
            project_id,
            roots,
            media_files=captured_files,
            replace=replace,
            cancelled=cancelled,
        )
        if media_files is not None:
            media_files.extend(captured_files)
        state = store.project_snapshot(workspace_id, project_id)
        _write_inventory_snapshot_or_invalidate(
            store,
            workspace_id,
            project_id,
            state.get("roots", []),
            media_files=captured_files,
            cancelled=cancelled,
        )
        return summary

    def remove_project_with_snapshot(store: DeviceMediaStore, workspace_id: str, project_id: str) -> None:
        original_remove_project(store, workspace_id, project_id)
        try:
            _snapshot_path(store, workspace_id, project_id).unlink(missing_ok=True)
        except OSError:
            pass

    DeviceMediaStore.scan = scan_with_snapshot
    DeviceMediaStore.probe_roots = probe_with_snapshot
    DeviceMediaStore.remove_project = remove_project_with_snapshot

    task_runtime.TASK_TYPES.add(_TASK_TYPE)

    def run_with_media_inventory(manager: Any, project_id: str, task_id: str) -> None:
        config = manager.project_loader(project_id)
        try:
            task = manager._task(manager._load(config), task_id)
        except Exception:
            return original_task_run(manager, project_id, task_id)
        if str(task.get("type", "")) != _TASK_TYPE:
            return original_task_run(manager, project_id, task_id)

        try:
            manager._update(config, task_id, status="running", stage="starting", message="素材扫描任务开始")
            if manager._cancel_requested(config, task_id):
                manager._update(config, task_id, status="cancelled", stage="cancelled", message="素材扫描已取消")
                return
            if not str(getattr(manager, "workspace_id", "") or ""):
                raise ValueError("素材扫描任务缺少 workspace_id")
            targets = task.get("targets", {}) if isinstance(task.get("targets"), dict) else {}
            request_id = str(targets.get("request_id", "") or "")
            if not request_id:
                raise ValueError("素材扫描任务缺少 request_id")
            store = DeviceMediaStore()
            request = _load_scan_request(store, request_id)
            workspace_id = str(manager.workspace_id)
            if request.get("workspace_id") != workspace_id or request.get("project_id") != project_id:
                raise ValueError("素材扫描请求与当前项目不匹配")
            roots = [str(value) for value in request.get("roots", []) if str(value)]
            if not roots:
                raise ValueError("素材扫描请求没有媒体目录")
            replace = bool(request.get("replace", False))
            if not _media_index_ready(config):
                raise ValueError("请先在时间线完成多机位同步；同步完成后镜序会建立媒体身份，再扫描本机素材")

            with manager._resource(config, task, "cpu", "media_inventory", "素材扫描"):
                try:
                    index = json.loads((config.output_dir / "material_index.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    index = {}
                cancelled = _scan_cancellation_reader(lambda: manager._cancel_requested(config, task_id))
                if isinstance(index, dict) and (index.get("clips") or index.get("groups")):
                    summary = store.scan(
                        workspace_id,
                        project_id,
                        index,
                        roots,
                        replace=replace,
                        cancelled=cancelled,
                    )
                else:
                    summary = store.probe_roots(
                        workspace_id,
                        project_id,
                        roots,
                        replace=replace,
                        cancelled=cancelled,
                    )

            project = type("InventoryProject", (), {})()
            project.project_id = project_id
            project.workspace_id = workspace_id
            project.index = index if isinstance(index, dict) else {}
            project.config = config
            inventory = inventory_payload(project, store, MediaRoleStore(config.output_dir))
            result = _safe_task_result(summary, inventory)
            manager._update(
                config,
                task_id,
                status="completed",
                stage="completed",
                result=result,
                message=f"素材扫描完成 · {result['files_seen']} 个文件",
            )
            # When the user adds a new local directory to an already-synced
            # media-directory project, automatically queue unified multicam_sync.
            # run_multicam_sync reuses the synced video master when only audio
            # files were added, so there is only one sync workflow end to end.
            if getattr(config, "is_media_directory", False):
                report = _read_json(Path(config.output_dir) / "sync" / "sync_report.json")
                if str(report.get("status", "")) == "completed":
                    from .sync_timeline_runtime import _unscanned_root_names

                    refreshed_config = manager.project_loader(project_id)
                    unscanned = _unscanned_root_names(refreshed_config, report)
                    if unscanned:
                        already_syncing = any(
                            str(row.get("type", "")) in {"multicam_sync", "align_recordings"}
                            and str(row.get("status", "")) in {"queued", "running"}
                            for row in manager.list(project_id)
                        )
                        if not already_syncing:
                            try:
                                manager.submit(
                                    project_id,
                                    "multicam_sync",
                                    {},
                                    idempotency_key=f"auto-sync-roots:{project_id}:{','.join(unscanned)}:{task_id}",
                                    actor="system",
                                )
                            except Exception:
                                pass
        except InventoryProjectionCancelled as error:
            manager._update(
                config, task_id, status="cancelled", stage="inventory_projection_cancelled",
                result={"device_local": True, "paths_exposed": False, "bindings_committed": True,
                        "inventory_published": False, "project_coverage_complete": False,
                        "selected_scan_entries": error.considered, "preview_rows_built": error.rows_built},
                message="已取消预览索引生成；已提交的本机素材绑定仍保留，未完成连接结果发布。",
            )
        except MediaScanCancelled:
            manager._update(config, task_id, status="cancelled", stage="cancelled", message="素材扫描已取消；原有本机素材绑定保持不变")
        except ResourceCancelled:
            manager._update(config, task_id, status="cancelled", stage="cancelled", message="等待素材扫描资源时已取消")
        except InventorySnapshotPublishError as error:
            manager._update(
                config,
                task_id,
                status="failed",
                stage="failed",
                error=str(error),
                message="素材绑定已提交，但索引快照发布失败；请重新扫描",
            )
        except Exception as error:
            manager._update(config, task_id, status="failed", stage="failed", error=str(error), message="素材扫描失败；原有本机素材绑定保持不变")
        finally:
            manager._threads.pop(task_id, None)

    task_runtime.TaskManager._run = run_with_media_inventory

    def make_handler_with_media_inventory(service: Any, web_root: Path):
        BaseHandler = original_make_handler(service, web_root)
        responses = web_server._JsonResponseCache()

        def response_key(project: Any, device: DeviceMediaStore):
            if inventory_payload is not _BOUND_INVENTORY_PAYLOAD:
                return None
            output_dir = Path(project.config.output_dir)
            workspace = str(getattr(project, "workspace_id", "") or "")
            project_id = str(project.project_id)
            return (
                project_id, workspace, web_server._json_directory_signature(output_dir),
                device.availability_signature(workspace, project_id),
                web_server._file_signature(_snapshot_path(device, workspace, project_id)),
                tuple((getattr(project.config, "camera_patterns", None) or {}).items()),
            )

        class Handler(BaseHandler):
            def _app_get(self, parsed):
                parts = web_server._parts(parsed.path)
                if (
                    len(parts) == 5
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "media-inventory"
                ):
                    self._local_only()
                    project = service.project(parts[3])
                    device = DeviceMediaStore()
                    self._send_json_bytes(responses.render(
                        lambda: response_key(project, device),
                        lambda: inventory_payload(project, device, MediaRoleStore(project.config.output_dir)),
                    ))
                    return
                return super()._app_get(parsed)

            def _app_post(self, parsed):
                parts = web_server._parts(parsed.path)
                if (
                    len(parts) == 5
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "media-binding"
                ):
                    body = web_server._body(self)
                    action = str(body.get("action", "scan") or "scan").strip().lower()
                    if action not in {"scan", "replace_and_scan"}:
                        return super()._app_post(parsed)
                    self._local_only()
                    current = _current_service(service)
                    project = current.project(parts[3])
                    active_scan = next(
                        (
                            task for task in current.tasks.list(project.project_id)
                            if str(task.get("type", "")) == _TASK_TYPE
                            and str(task.get("status", "")) in {"queued", "running"}
                        ),
                        None,
                    )
                    if active_scan is not None:
                        raise web_server.ApiError(
                            web_server.HTTPStatus.CONFLICT,
                            "当前项目已有本机素材扫描正在进行；请等待完成或先取消当前扫描，再提交新的素材位置。",
                        )
                    if not _media_index_ready(getattr(project, "config", None)):
                        raise web_server.ApiError(
                            web_server.HTTPStatus.CONFLICT,
                            "请先在时间线完成多机位同步；同步完成后镜序会建立媒体身份，再扫描本机素材。",
                        )
                    roots = _normalize_roots(body.get("roots", []))
                    store = DeviceMediaStore()
                    workspace_id = _workspace_id(current)
                    request_id = _store_scan_request(
                        store,
                        workspace_id=workspace_id,
                        project_id=project.project_id,
                        roots=roots,
                        replace=action == "replace_and_scan",
                    )
                    task = current.tasks.submit(
                        project.project_id,
                        _TASK_TYPE,
                        {"request_id": request_id},
                        idempotency_key=f"media_inventory_scan:{project.project_id}:{request_id}",
                        actor="desktop",
                    )
                    self._send_json(
                        {
                            "contract": "media_inventory_scan.v1",
                            "project_id": project.project_id,
                            "task": task,
                        },
                        web_server.HTTPStatus.ACCEPTED,
                    )
                    return
                return super()._app_post(parsed)

        return Handler

    web_server.make_handler = make_handler_with_media_inventory
    _INSTALLED = True


__all__ = ["install_media_inventory_task_runtime", "inventory_payload"]
