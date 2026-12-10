from __future__ import annotations

from collections import OrderedDict
import os
from pathlib import Path
from threading import Lock
from typing import Any

from .device_runtime_settings import application_support_root, load_runtime_settings, save_runtime_settings
from .device_tasks import get_device_task_manager, initialize_device_tasks
from .identity_runtime import IdentityRuntime
from .clapperboard_ocr import extract_clapperboard_proposal
from .local_vision_runtime import LocalVisionRuntime, LocalVisionRuntimeConfig
from .media_batch_relink import preview_directory_relink
from .media_identity import DeviceMediaStore
from .media_reader import _probe
from .runtime_diagnostics import environment_payload

_INSTALLED = False
_SOURCE_TIMECODE_CACHE_LOCK = Lock()
_SOURCE_TIMECODE_CACHE: OrderedDict[tuple[str, int, int], Any] = OrderedDict()
_SOURCE_TIMECODE_CACHE_MAX = 2048


def _probe_source_timecode_cached(path: Path | None) -> Any:
    if path is None:
        return None
    try:
        resolved = path.resolve(strict=True)
        stat_result = resolved.stat()
    except OSError:
        return None
    if not resolved.is_file():
        return None
    key = (str(resolved), stat_result.st_mtime_ns, stat_result.st_size)
    with _SOURCE_TIMECODE_CACHE_LOCK:
        if key in _SOURCE_TIMECODE_CACHE:
            _SOURCE_TIMECODE_CACHE.move_to_end(key)
            return _SOURCE_TIMECODE_CACHE[key]
    timing = _probe(resolved, timeout_seconds=2.0)
    with _SOURCE_TIMECODE_CACHE_LOCK:
        _SOURCE_TIMECODE_CACHE[key] = timing
        _SOURCE_TIMECODE_CACHE.move_to_end(key)
        while len(_SOURCE_TIMECODE_CACHE) > _SOURCE_TIMECODE_CACHE_MAX:
            _SOURCE_TIMECODE_CACHE.popitem(last=False)
    return timing


def _current_service(service: Any) -> Any:
    current = getattr(service, "current", None)
    return current if current is not None else service


def _workspace_root(service: Any) -> Path:
    current = _current_service(service)
    workspace = getattr(current, "workspace", None)
    config_path = getattr(workspace, "config_path", None)
    return Path(config_path).parent if config_path else Path.cwd()


def _workspace_id(service: Any) -> str:
    current = _current_service(service)
    workspace = getattr(current, "workspace", None)
    return str(getattr(workspace, "workspace_id", "") or "")


def _normalize_roots(raw: object) -> list[str]:
    if not isinstance(raw, list):
        raise ValueError("media roots 必须是数组")
    roots: list[str] = []
    for value in raw:
        text = str(value or "").strip()
        if not text:
            continue
        path = Path(text).expanduser()
        if not path.is_dir() or not os.access(path, os.R_OK | os.X_OK):
            raise ValueError(f"媒体目录不存在或不可读取：{path}")
        resolved = str(path.resolve())
        if resolved not in roots:
            roots.append(resolved)
    if not roots:
        raise ValueError("至少选择一个媒体目录")
    return roots


def _media_summary(service: Any, project: Any) -> dict[str, Any]:
    store = DeviceMediaStore(create=False)
    workspace_id = _workspace_id(service)
    # Recovery/status GETs consume the last explicit scan/confirmation
    # snapshot. Playback remains the content-identity verification boundary
    # for the one clip being opened.
    project.reload_if_changed()
    summary = store.summary(workspace_id, project.project_id, project.index, verify_content=False)
    if project.config.is_media_directory and not (project.index.get("clips") or project.index.get("groups")):
        summary["pending_analysis"] = True
        roots = summary["roots"] or [str(root) for root in project.config.media_roots]
        summary["roots"] = roots
        summary["unavailable_roots"] = [
            root for root in roots if not Path(root).is_dir() or not os.access(root, os.R_OK | os.X_OK)
        ]
    return summary


def _local_runtime_payload(service: Any) -> dict[str, Any]:
    settings = load_runtime_settings()
    model = str(settings.get("local_vision_model", "") or "")
    vision = LocalVisionRuntime(LocalVisionRuntimeConfig.from_env(model)).public()
    identity = IdentityRuntime.public()
    root = _workspace_root(service)
    return {
        "contract": "local_runtime.v1",
        "auto_transcribe_after_sync": bool(settings.get("auto_transcribe_after_sync", False)),
        "local_vision_enabled": bool(settings.get("local_vision_enabled", False)),
        "local_vision_model": model,
        "face_identity_enabled": bool(settings.get("face_identity_enabled", False)),
        "speaker_identity_enabled": bool(settings.get("speaker_identity_enabled", False)),
        "vision": vision,
        "identity": identity,
        "mlx_cache_bytes": int(vision.get("cache_bytes", 0) or 0),
        "model_root": str(application_support_root() / "models"),
        "environment": environment_payload([root]),
    }


def _cancel_active_device_tasks(device_tasks: Any, task_type: str, *, kind: str = "") -> None:
    for task in device_tasks.list():
        if task.get("type") != task_type or task.get("status") not in {"queued", "running"}:
            continue
        if kind and str((task.get("targets") or {}).get("kind", "") or "") != kind:
            continue
        task_id = str(task.get("task_id", "") or "")
        if task_id:
            device_tasks.cancel(task_id)


def _apply_runtime_action(service: Any, payload: dict[str, Any]) -> dict[str, Any]:
    action = str(payload.get("action", "set") or "set").strip().lower()
    settings = load_runtime_settings()
    device_tasks = get_device_task_manager()
    submitted: dict[str, Any] | None = None
    if action == "set":
        update: dict[str, Any] = {}
        if "auto_transcribe_after_sync" in payload:
            update["auto_transcribe_after_sync"] = bool(payload.get("auto_transcribe_after_sync"))
        if "local_vision_enabled" in payload:
            update["local_vision_enabled"] = bool(payload.get("local_vision_enabled"))
        if "local_vision_model" in payload:
            update["local_vision_model"] = str(payload.get("local_vision_model", "") or "").strip()
        if "face_identity_enabled" in payload:
            update["face_identity_enabled"] = bool(payload.get("face_identity_enabled"))
        if "speaker_identity_enabled" in payload:
            update["speaker_identity_enabled"] = bool(payload.get("speaker_identity_enabled"))
        if update:
            old_model = str(settings.get("local_vision_model", "") or "")
            settings = save_runtime_settings(update)
            new_model = str(settings.get("local_vision_model", "") or "")
            vision_enabled = bool(settings.get("local_vision_enabled", False))
            vision_changed = not vision_enabled or new_model != old_model
            if vision_changed:
                _cancel_active_device_tasks(device_tasks, "local_vision_prepare")
                LocalVisionRuntime.stop()
                if not vision_enabled:
                    device_tasks.supersede(
                        "local_vision_prepare",
                        reason="本地视觉已关闭；过去的模型准备失败不再需要处理",
                    )
                elif old_model and new_model != old_model:
                    device_tasks.supersede(
                        "local_vision_prepare",
                        model=old_model,
                        reason=f"视觉模型已切换为 {new_model}；旧模型 {old_model} 的准备失败已被取代",
                    )
            if "face_identity_enabled" in update and not bool(settings.get("face_identity_enabled", False)):
                _cancel_active_device_tasks(device_tasks, "identity_runtime_prepare", kind="face")
                device_tasks.supersede(
                    "identity_runtime_prepare",
                    kind="face",
                    reason="人脸身份能力已关闭；过去的人脸运行时准备失败不再需要处理",
                )
            if "speaker_identity_enabled" in update and not bool(settings.get("speaker_identity_enabled", False)):
                _cancel_active_device_tasks(device_tasks, "identity_runtime_prepare", kind="speaker")
                device_tasks.supersede(
                    "identity_runtime_prepare",
                    kind="speaker",
                    reason="声纹身份能力已关闭；过去的声纹运行时准备失败不再需要处理",
                )
    elif action == "prepare":
        model = str(settings.get("local_vision_model", "") or "")
        submitted = device_tasks.submit(
            "local_vision_prepare",
            {"model": model},
            idempotency_key=f"local-vision:{model}",
            actor="desktop",
        )
    elif action == "prepare_identity":
        kind = str(payload.get("kind", "") or "").strip().lower()
        if kind not in {"face", "speaker"}:
            raise ValueError("identity kind 必须是 face 或 speaker")
        submitted = device_tasks.submit(
            "identity_runtime_prepare",
            {"kind": kind},
            idempotency_key=f"identity-runtime:{kind}",
            actor="desktop",
        )
    elif action == "stop":
        _cancel_active_device_tasks(device_tasks, "local_vision_prepare")
        LocalVisionRuntime.stop()
    else:
        raise ValueError("不支持的 local runtime action")
    result = _local_runtime_payload(service)
    if submitted is not None:
        result["device_task"] = submitted
    return result


def _dir_bytes(path: Path) -> int:
    if not path.exists() or path.is_symlink():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        try:
                            total += entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            pass
        except OSError:
            pass
    return total


def _storage_summary_payload(current: Any) -> dict[str, Any]:
    from .config import ProjectConfig
    from .device_runtime_settings import application_support_root
    from .multicam_sync_engine import sync_cache_root
    from .workspace_db import workspace_database_path

    app_root = application_support_root()
    ws_id = _workspace_id(current)
    ws_db_path = workspace_database_path(ws_id)
    ws_dir = ws_db_path.parent

    models_bytes = _dir_bytes(app_root / "models")
    speech_bytes = _dir_bytes(app_root / "speech")
    runtime_bytes = _dir_bytes(app_root / "runtime")
    resolve_deliveries_bytes = _dir_bytes(app_root / "resolve-deliveries")
    workspace_db_bytes = sum(
        _dir_bytes(ws_db_path.with_name(ws_db_path.name + suffix))
        for suffix in ("", "-wal", "-shm")
    )
    frames_bytes = _dir_bytes(ws_dir / "frames")
    identity_frames_bytes = _dir_bytes(ws_dir / "identity-frames")
    device_total = (
        models_bytes
        + speech_bytes
        + runtime_bytes
        + resolve_deliveries_bytes
        + workspace_db_bytes
        + frames_bytes
        + identity_frames_bytes
    )

    projects: list[dict[str, Any]] = []
    reclaimable_total = 0
    for entry in current.registry.list():
        try:
            cfg = ProjectConfig.from_file(entry.config_path)
            project_root = Path(entry.config_path).parent
            output_dir = cfg.output_dir
            sync_audio_cache_bytes = (
                _dir_bytes(sync_cache_root(output_dir) / "audio")
                + _dir_bytes(sync_cache_root(output_dir) / "recording-fingerprints")
                + _dir_bytes(output_dir / ".multicam-sync" / "work" / "audio")
                + _dir_bytes(output_dir / ".multicam-sync" / "work" / "recording-fingerprints")
            )
            transcript_cache_bytes = _dir_bytes(cfg.transcript_dir)
            total_bytes = _dir_bytes(project_root)
            authoritative_bytes = max(0, total_bytes - sync_audio_cache_bytes - transcript_cache_bytes)
            has_active_task = any(
                t.get("status") in {"queued", "running"} for t in current.tasks.list(entry.project_id)
            )
        except Exception:
            sync_audio_cache_bytes = 0
            transcript_cache_bytes = 0
            total_bytes = 0
            authoritative_bytes = 0
            has_active_task = False
        reclaimable_total += sync_audio_cache_bytes
        projects.append(
            {
                "project_id": entry.project_id,
                "name": entry.name,
                "authoritative_bytes": authoritative_bytes,
                "sync_audio_cache_bytes": sync_audio_cache_bytes,
                "transcript_cache_bytes": transcript_cache_bytes,
                "total_bytes": total_bytes,
                "has_active_task": has_active_task,
            }
        )

    return {
        "contract": "desktop_storage.v1",
        "device_root": str(app_root),
        "device_assets": {
            "models_bytes": models_bytes,
            "speech_bytes": speech_bytes,
            "runtime_bytes": runtime_bytes,
            "resolve_deliveries_bytes": resolve_deliveries_bytes,
            "workspace_db_bytes": workspace_db_bytes,
            "frames_bytes": frames_bytes,
            "identity_frames_bytes": identity_frames_bytes,
            "total_bytes": device_total,
        },
        "projects": projects,
        "reclaimable_sync_cache_bytes": reclaimable_total,
    }


def install_desktop_runtime() -> None:
    """Expose Desktop-only parity adapters over existing Python Core stores.

    These routes are Host-local management surfaces. They delegate diagnostics,
    project lifecycle, runtime preparation, collaboration access and device-local
    media binding to existing Core implementations and never gain Review or
    Editorial Decision authority.
    """
    global _INSTALLED
    if _INSTALLED:
        return

    from . import web_server

    device_tasks = initialize_device_tasks()
    original_make_handler = web_server.make_handler

    def make_handler_with_desktop(service: Any, web_root: Path):
        BaseHandler = original_make_handler(service, web_root)

        class Handler(BaseHandler):
            def _app_get(self, parsed):
                parts = web_server._parts(parsed.path)
                current = _current_service(service)
                if parts == ["api", "v1", "device-tasks"]:
                    self._local_only()
                    self._send_json({"contract": "device_tasks.v1", "tasks": device_tasks.list()})
                    return
                if parts == ["api", "v1", "desktop-status"]:
                    self._local_only()
                    root = _workspace_root(current)
                    device_store = DeviceMediaStore()
                    device = device_store.load()
                    workspace = getattr(current, "workspace", None)
                    self._send_json(
                        {
                            "contract": "desktop_status.v1",
                            "workspace": {
                                "workspace_id": _workspace_id(current),
                                "name": str(getattr(workspace, "name", "") or ""),
                                "path": str(root),
                                "projects": len(current.registry.list()),
                            },
                            "environment": environment_payload([root]),
                            "device_media": {
                                "version": int(device.get("version", 0) or 0),
                                "device_id": str(device.get("device_id", "") or ""),
                                "device_name": str(device.get("device_name", "") or ""),
                                "state_path": str(device_store.path),
                            },
                        }
                    )
                    return
                if parts == ["api", "v1", "desktop-local-runtime"]:
                    self._local_only()
                    self._send_json(_local_runtime_payload(current))
                    return
                if parts == ["api", "v1", "desktop-storage"]:
                    self._local_only()
                    self._send_json(_storage_summary_payload(current))
                    return
                if parts == ["api", "v1", "desktop-collaboration"]:
                    self._local_only()
                    self._send_json(
                        {
                            "contract": "desktop_collaboration.v1",
                            "workspace_id": _workspace_id(current),
                            "users": current.collaborators.list_users(),
                            "audit": current.collaborators.audit(),
                        }
                    )
                    return
                if (
                    len(parts) == 5
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "media-binding"
                ):
                    self._local_only()
                    project = current.project(parts[3])
                    self._send_json(
                        {
                            "contract": "media_binding.v1",
                            "project_id": project.project_id,
                            "summary": _media_summary(current, project),
                        }
                    )
                    return
                return super()._app_get(parsed)

            def _app_post(self, parsed):
                parts = web_server._parts(parsed.path)
                current = _current_service(service)
                if parts == ["api", "v1", "device-tasks"]:
                    self._local_only()
                    payload = web_server._body(self)
                    try:
                        task = device_tasks.submit(
                            str(payload.get("type", "") or ""),
                            payload.get("targets", {}),
                            str(payload.get("idempotency_key", "") or ""),
                            str(payload.get("actor", "desktop") or "desktop"),
                        )
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    self._send_json(task, web_server.HTTPStatus.ACCEPTED)
                    return
                if (
                    len(parts) == 4
                    and parts[:3] == ["api", "v1", "device-tasks"]
                    and parts[3]
                ):
                    self._local_only()
                    try:
                        self._send_json(device_tasks.cancel(parts[3]))
                    except KeyError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.NOT_FOUND, "device task 不存在") from error
                    return
                if parts == ["api", "v1", "projects", "preflight"]:
                    self._local_only()
                    self._send_json(
                        {
                            "contract": "project_preflight.v1",
                            "preflight": current.registry.preflight_create(web_server._body(self)),
                        }
                    )
                    return
                if parts == ["api", "v1", "desktop-local-runtime"]:
                    self._local_only()
                    self._send_json(_apply_runtime_action(current, web_server._body(self)))
                    return
                if (
                    len(parts) == 4
                    and parts[:3] == ["api", "v1", "desktop-collaboration"]
                    and parts[3]
                ):
                    self._local_only()
                    user = current.collaborators.update_user(parts[3], web_server._body(self))
                    self._send_json(
                        {
                            "contract": "desktop_collaboration.v1",
                            "workspace_id": _workspace_id(current),
                            "user": user,
                            "users": current.collaborators.list_users(),
                            "audit": current.collaborators.audit(),
                        }
                    )
                    return
                if (
                    len(parts) == 7
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "clips"
                    and parts[6] == "source-timecode"
                ):
                    self._local_only()
                    project = current.project(parts[3])
                    project.reload_if_changed()
                    clip = project.clips.get(parts[5])
                    if not isinstance(clip, dict):
                        raise web_server.ApiError(web_server.HTTPStatus.NOT_FOUND, "clip 不存在")
                    media_path = project.resolve_media_path(clip)
                    path = Path(media_path) if media_path else None
                    timing = _probe_source_timecode_cached(path)
                    rate = timing.frame_rate if timing is not None else None
                    self._send_json({
                        "clip_id": parts[5],
                        "media_id": str(clip.get("media_id", "") or ""),
                        "filename": path.name if path is not None else "",
                        "start_timecode": timing.timecode if rate else "",
                        "frame_rate": {"numerator": rate[0], "denominator": rate[1]} if rate else None,
                    })
                    return
                if (
                    len(parts) == 7
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "clips"
                    and parts[6] == "clapperboard-ocr"
                ):
                    self._local_only()
                    project = current.project(parts[3])
                    clip_id = parts[5]
                    project.reload_if_changed()
                    clip = project.clips.get(clip_id)
                    if not isinstance(clip, dict):
                        raise web_server.ApiError(web_server.HTTPStatus.NOT_FOUND, "clip 不存在")
                    media_path = project.resolve_media_path(clip)
                    if not media_path or not Path(media_path).is_file():
                        raise web_server.ApiError(
                            web_server.HTTPStatus.BAD_REQUEST,
                            "当前设备未找到该片段的本地视频文件，请先连接本机素材",
                        )
                    try:
                        proposal = extract_clapperboard_proposal(media_path)
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    self._send_json(proposal)
                    return
                if (
                    len(parts) == 5
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "media-relink-preview"
                ):
                    self._local_only()
                    project = current.project(parts[3])
                    payload = web_server._body(self)
                    scan_root = str(payload.get("scan_root", "") or "").strip()
                    if not scan_root:
                        raise web_server.ApiError(
                            web_server.HTTPStatus.BAD_REQUEST,
                            "scan_root 为必填项",
                        )
                    max_files = payload.get("max_files", 20000)
                    try:
                        max_files_int = max(1, min(int(max_files), 50000))
                    except (TypeError, ValueError):
                        max_files_int = 20000
                    project.reload_if_changed()
                    try:
                        preview = preview_directory_relink(
                            project.index,
                            scan_root,
                            max_files=max_files_int,
                        )
                    except ValueError as error:
                        raise web_server.ApiError(web_server.HTTPStatus.BAD_REQUEST, str(error)) from error
                    self._send_json(preview)
                    return
                if (
                    len(parts) == 5
                    and parts[:3] == ["api", "v1", "projects"]
                    and parts[4] == "media-binding"
                ):
                    self._local_only()
                    project = current.project(parts[3])
                    payload = web_server._body(self)
                    action = str(payload.get("action", "scan") or "scan").strip().lower()
                    store = DeviceMediaStore()
                    workspace_id = _workspace_id(current)
                    if action in {"add_source_roots", "replace_source_roots"}:
                        # Before identities exist, update only this device's source
                        # directories. The sync task will inspect their contents.
                        with current.tasks._lock:
                            if any(
                                task.get("type") in {"multicam_sync", "prepare_project", "media_inventory_scan"}
                                and task.get("status") in {"queued", "running"}
                                for task in current.tasks.list(project.project_id)
                            ):
                                raise web_server.ApiError(web_server.HTTPStatus.CONFLICT, "当前项目有同步或扫描任务，请结束后再更改素材目录")
                            project.reload_if_changed()
                            summary = _media_summary(current, project)
                            if not project.config.is_media_directory or (
                                action == "replace_source_roots" and not summary.get("pending_analysis")
                            ):
                                raise web_server.ApiError(web_server.HTTPStatus.CONFLICT, "项目已有媒体身份，请通过内容校验重新连接")
                            roots = _normalize_roots(payload.get("roots"))
                            if action == "add_source_roots":
                                store.add_roots(workspace_id, project.project_id, [*summary["roots"], *roots])
                            else:
                                store.replace_roots(workspace_id, project.project_id, roots)
                        self._send_json({
                            "contract": "media_binding.v1",
                            "project_id": project.project_id,
                            "summary": _media_summary(current, project),
                        })
                        return
                    if action == "confirm_provisional":
                        store.confirm_provisional(
                            workspace_id,
                            project.project_id,
                            str(payload.get("media_id", "") or ""),
                            str(payload.get("candidate_path", "") or ""),
                        )
                        # The confirmation write is already the durable device
                        # binding boundary; do not re-hash the whole project
                        # synchronously while returning the UI response.
                        summary = store.summary(
                            workspace_id,
                            project.project_id,
                            project.index,
                            verify_content=False,
                        )
                        project.reload()
                        self._send_json(
                            {
                                "contract": "media_binding.v1",
                                "project_id": project.project_id,
                                "summary": summary,
                            }
                        )
                        return
                    if action in {"scan", "replace_and_scan"}:
                        raise web_server.ApiError(
                            web_server.HTTPStatus.SERVICE_UNAVAILABLE,
                            "素材扫描 durable runtime 未安装；禁止退回同步扫描",
                        )
                    raise web_server.ApiError(
                        web_server.HTTPStatus.BAD_REQUEST,
                        "不支持的 media binding action",
                    )
                return super()._app_post(parsed)

        return Handler

    web_server.make_handler = make_handler_with_desktop
    _INSTALLED = True
