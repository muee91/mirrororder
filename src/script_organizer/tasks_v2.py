from __future__ import annotations

import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from threading import RLock, Thread, local
from time import monotonic
from typing import Any, Callable
from uuid import uuid4

try:
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None
try:
    import msvcrt
except ImportError:  # pragma: no cover
    msvcrt = None

from .analysis_runtime import analyze, generated_sync_fcpxml
from .asr_runtime import ASRRuntime
from .auto_resolver import resolve_project
from .config import ProjectConfig
from .media_identity import DeviceMediaStore
from .models import Clip
from .multicam_sync_engine import run_multicam_sync, run_recording_alignment_only
from .resource_scheduler import ResourceCancelled
from .transcript import TranscriptStore


TASK_TYPES = {
    "prepare_project",
    "scene_interval_prepare",
    "multicam_sync",
    "align_recordings",
    "incremental_analyze",
    "slate_ocr",
    "auto_resolve",
    "transcribe",
    "evidence_extract",
    "identity_index",
}
PROCESS_RUNNER_ID = "host_" + uuid4().hex
_MAX_TASK_LOGS = 2000
# 每进程只做一次"重启恢复"：把其他 runner 的 queued/running 标记为
# interrupted。若在每次 _load 都做，两个 Host 进程服务同一 workspace 时会
# 互相把对方正在跑的任务反复打成 interrupted（GET 触发写风暴 + 重复提交）。
_RECOVERED_TASK_PATHS: set[str] = set()
_RECOVERY_LOCK = RLock()
_FILE_LOCK_STATE = local()


@contextmanager
def _file_lock(path: Path):
    """Serialize task-file read/modify/write across Host processes."""
    key = str(path.resolve())
    held = getattr(_FILE_LOCK_STATE, "paths", set())
    if key in held:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with lock_path.open("a+b") as handle:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        elif msvcrt is not None:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        held = set(held)
        held.add(key)
        _FILE_LOCK_STATE.paths = held
        try:
            yield
        finally:
            held.remove(key)
            _FILE_LOCK_STATE.paths = held
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_json(path: Path, fallback: object) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return fallback


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _clip_from_index(item: dict[str, Any], media_path: str) -> Clip:
    duration = Fraction(str(item.get("duration", 0) or 0))
    timeline_start = Fraction(str(item.get("timeline_start", 0) or 0))
    timeline_end = Fraction(str(item.get("timeline_end", float(timeline_start + duration)) or float(timeline_start + duration)))
    source_start = Fraction(str(item.get("source_start", 0) or 0))
    raw_source_end = item.get("source_end")
    source_end = Fraction(str(raw_source_end)) if raw_source_end is not None else source_start + duration
    return Clip(
        clip_id=str(item.get("clip_id", "") or ""),
        name=str(item.get("name", "") or Path(media_path).stem),
        camera=str(item.get("camera", "?") or "?"),
        media_path=media_path,
        timeline_start=timeline_start,
        timeline_end=timeline_end,
        duration=duration,
        # Preserve the probe result from material_index.  Checking only the
        # path would turn a present-but-undecodable clip back into exists=True.
        exists=bool(item.get("exists", bool(media_path and Path(media_path).is_file())))
        and bool(media_path and Path(media_path).is_file()),
        source_asset_id=str(item.get("source_asset_id", "") or ""),
        source_start=source_start,
        source_end=source_end,
        media_id=str(item.get("media_id", "") or ""),
        probe_status=str(item.get("probe_status", "unprobed") or "unprobed"),
        probe_error=str(item.get("probe_error", "") or ""),
        fps=float(item["fps"]) if item.get("fps") is not None else None,
        timecode=str(item.get("timecode", "") or ""),
        rotation=int(item["rotation"]) if item.get("rotation") is not None else None,
    )


def _analysis_inputs_available(config: ProjectConfig) -> bool:
    if config.is_fcpxml:
        return bool(config.script and config.script.is_file() and config.fcpxml and config.fcpxml.exists())
    if config.is_media_directory:
        return bool(
            any(root.exists() for root in (config.media_roots or ((config.media_root,) if config.media_root else ())))
            or generated_sync_fcpxml(config).exists()
        )
    return False


def _sync_analysis_config(config: ProjectConfig) -> ProjectConfig:
    """Build the cheap post-sync analysis view used to publish media identities.

    A direct ``multicam_sync`` action must leave a usable project index behind,
    but it must not implicitly start ASR/model work.  The generated synchronized
    FCPXML is already the authoritative media arrangement, so cache-only
    analysis is enough to publish clip/group identities for later device scans.
    """
    if str(getattr(config, "asr_backend", "cache") or "cache").strip().lower() == "cache":
        return config
    try:
        return replace(config, asr_backend="cache")
    except TypeError:
        # Small compatibility doubles used by older integrations are not
        # dataclasses; they already have no model runtime to start.
        return config


class TaskManager:
    """Persistent, staged project jobs with restart-safe interruption semantics.

    A restarted Host never pretends an old in-memory thread is still running.
    Re-submitting an interrupted task is safe because sync/ASR/analysis stages use
    deterministic artifacts and caches.
    """

    def __init__(self, project_loader: Callable[[str], ProjectConfig], workspace_id: str = ""):
        self.project_loader = project_loader
        self.workspace_id = workspace_id
        self._lock = RLock()
        self._threads: dict[str, Thread] = {}

    def _path(self, config: ProjectConfig) -> Path:
        return config.output_dir / "tasks.json"

    def _load(self, config: ProjectConfig) -> dict[str, Any]:
        raw = _read_json(self._path(config), {"version": 2, "tasks": []})
        if not isinstance(raw, dict) or not isinstance(raw.get("tasks"), list):
            return {"version": 2, "tasks": []}
        tasks = raw["tasks"]
        path = str(self._path(config))
        with _RECOVERY_LOCK:
            first_read_this_process = path not in _RECOVERED_TASK_PATHS
            _RECOVERED_TASK_PATHS.add(path)
        changed = False
        if first_read_this_process:
            for task in tasks:
                if not isinstance(task, dict):
                    continue
                if task.get("status") in {"queued", "running"} and task.get("runner_id") != PROCESS_RUNNER_ID:
                    task["status"] = "interrupted"
                    task["interrupted_at"] = task.get("interrupted_at") or _now()
                    task.setdefault("logs", []).append("Host 已重启；旧内存任务标记为 interrupted，可安全重跑")
                    changed = True
        payload = {"version": 2, "tasks": tasks}
        if changed:
            path = self._path(config)
            with _file_lock(path):
                latest = _read_json(path, payload)
                if isinstance(latest, dict) and isinstance(latest.get("tasks"), list):
                    for task in latest["tasks"]:
                        if isinstance(task, dict) and task.get("status") in {"queued", "running"} and task.get("runner_id") != PROCESS_RUNNER_ID:
                            task["status"] = "interrupted"
                            task["interrupted_at"] = task.get("interrupted_at") or _now()
                            task.setdefault("logs", []).append("Host 已重启；旧内存任务标记为 interrupted，可安全重跑")
                    payload = {"version": 2, "tasks": latest["tasks"]}
                _write_json(path, payload)
        return payload

    @staticmethod
    def _prune_tasks(
        tasks: list[dict[str, Any]],
        *,
        max_terminal: int = 100,
        max_logs_per_task: int = 200,
    ) -> list[dict[str, Any]]:
        if not tasks:
            return []
        for task in tasks:
            logs = task.get("logs")
            if isinstance(logs, list) and len(logs) > max_logs_per_task:
                task["logs"] = logs[-max_logs_per_task:]
        keep_indices: set[int] = set()
        latest_completed_by_type: dict[str, int] = {}
        terminal_indices: list[int] = []
        for idx, task in enumerate(tasks):
            status = str(task.get("status", "") or "")
            if status in {"queued", "running"}:
                keep_indices.add(idx)
                continue
            terminal_indices.append(idx)
            if status == "completed":
                ttype = str(task.get("type", "") or "")
                if ttype:
                    latest_completed_by_type[ttype] = idx
        keep_indices.update(latest_completed_by_type.values())
        if max_terminal > 0:
            keep_indices.update(terminal_indices[-max_terminal:])
        return [tasks[idx] for idx in sorted(keep_indices)]

    def _save(self, config: ProjectConfig, payload: dict[str, Any]) -> None:
        raw_tasks = payload.get("tasks")
        if isinstance(raw_tasks, list):
            payload = {**payload, "tasks": self._prune_tasks([t for t in raw_tasks if isinstance(t, dict)])}
        _write_json(self._path(config), payload)

    def list(self, project_id: str) -> list[dict[str, Any]]:
        config = self.project_loader(project_id)
        return list(reversed(self._load(config)["tasks"]))

    def submit(
        self,
        project_id: str,
        task_type: str,
        targets: dict[str, Any] | None = None,
        idempotency_key: str = "",
        actor: str = "human",
    ) -> dict[str, Any]:
        if task_type not in TASK_TYPES:
            raise ValueError("不支持的任务类型")
        config = self.project_loader(project_id)
        targets = targets if isinstance(targets, dict) else {}
        if task_type == "scene_interval_prepare":
            from .scene_interval_prepare import validate_targets
            validate_targets(targets)
        affected = self._affected_group_ids(config, targets) if task_type in {"incremental_analyze", "transcribe"} else []
        canonical = json.dumps({"type": task_type, "targets": targets}, ensure_ascii=False, sort_keys=True)
        key = idempotency_key or hashlib.sha1(canonical.encode("utf-8")).hexdigest()
        with self._lock, _file_lock(self._path(config)):
            payload = self._load(config)
            for task in payload["tasks"]:
                if task.get("idempotency_key") == key and task.get("status") in {"queued", "running", "completed"}:
                    return task
            task = {
                "task_id": "task_" + uuid4().hex,
                "project_id": project_id,
                "type": task_type,
                "targets": targets,
                "affected_group_ids": affected,
                "idempotency_key": key,
                "runner_id": PROCESS_RUNNER_ID,
                "status": "queued",
                "stage": "queued",
                "progress": {},
                "actor": actor[:80],
                "created_at": _now(),
                "started_at": "",
                "completed_at": "",
                "error": "",
                "message": "任务已排队",
                "result": {},
                "logs": ["任务已排队"],
            }
            payload["tasks"].append(task)
            self._save(config, payload)
            thread = Thread(target=self._run, args=(project_id, task["task_id"]), daemon=True)
            self._threads[task["task_id"]] = thread
            thread.start()
            return task

    def cancel(self, project_id: str, task_id: str) -> dict[str, Any]:
        config = self.project_loader(project_id)
        with self._lock, _file_lock(self._path(config)):
            payload = self._load(config)
            task = self._task(payload, task_id)
            if task["status"] == "queued":
                task["cancel_requested"] = True
                task["status"] = "cancelled"
                task["stage"] = "cancelled"
                task["message"] = "任务在启动前取消"
                task["completed_at"] = _now()
                task["logs"].append("任务在启动前取消")
            elif task["status"] == "running":
                task["cancel_requested"] = True
                task["message"] = "已请求取消；当前可中断阶段会停止"
                task["logs"].append("已请求取消；当前可中断阶段会停止")
            task["updated_at"] = _now()
            self._save(config, payload)
            return task

    def _cancel_requested(self, config: ProjectConfig, task_id: str) -> bool:
        return bool(self._task(self._load(config), task_id).get("cancel_requested"))

    def _task_message_reporter(self, config: ProjectConfig, task_id: str, interval: float = 0.5) -> Callable[[str], None]:
        """Persist worker output at a bounded rate instead of fsyncing every line."""
        state = {"last": 0.0}

        def report(text: str) -> None:
            message = str(text or "").strip()
            if not message:
                return
            now = monotonic()
            # Persist phase transitions even when the vendor finished the prior
            # phase in under the normal log throttle interval. Otherwise the
            # UI may claim "盘点素材" for an entire silent audio extraction.
            phase_transition = message.startswith((
                "盘点素材与时间码",
                "提取同步音频缓存",
                "音频互相关同步",
                "压缩全机停机间隙",
                "生成标准 FCPXML",
                "校验 FCPXML",
                "生成剪映",
                "生成 Premiere",
            ))
            if state["last"] and now - state["last"] < interval and not phase_transition:
                return
            state["last"] = now
            self._update(config, task_id, message=message)

        return report

    def _post_sync_analysis(self, project_id: str, config: ProjectConfig, task: dict[str, Any]) -> dict[str, Any]:
        """Publish the media index before a direct sync task becomes complete."""
        if not _analysis_inputs_available(config):
            raise ValueError("多机位同步已完成，但缺少可读取的素材或同步产物，无法建立媒体身份索引")
        task_id = str(task["task_id"])
        self._update(config, task_id, stage="analysis", message="多机位同步完成，正在建立媒体身份索引")
        analysis = analyze(
            _sync_analysis_config(config),
            cancelled=lambda: self._cancel_requested(config, task_id),
            workspace_id=self.workspace_id,
            project_id=project_id,
        )
        return analysis["index"]["stats"]

    def _run(self, project_id: str, task_id: str) -> None:
        config = self.project_loader(project_id)
        try:
            self._update(config, task_id, status="running", stage="starting", message="任务开始")
            if self._cancel_requested(config, task_id):
                self._update(config, task_id, status="cancelled", stage="cancelled", message="任务已取消")
                return
            task = self._task(self._load(config), task_id)
            if task["type"] == "prepare_project":
                result = self._prepare_project(project_id, config, task)
                if result.get("cancelled"):
                    self._update(config, task_id, status="cancelled", stage="cancelled", result=result, message="任务已取消")
                    return
            elif task["type"] == "scene_interval_prepare":
                result = self._prepare_scene_interval(project_id, config, task)
                if result.get("status") == "cancelled":
                    self._update(config, task_id, status="cancelled", stage="cancelled", result=result)
                    return
            elif task["type"] == "multicam_sync":
                self._update(config, task_id, stage="sync")
                result = run_multicam_sync(
                    config,
                    self._task_message_reporter(config, task_id),
                    progress=lambda done, total: self._update(
                        config, task_id, progress={"done": done, "total": total}
                    ),
                    cancel_requested=lambda: self._cancel_requested(config, task_id),
                    sync_context=(self.workspace_id, project_id, task_id),
                )
                if result.get("status") == "completed":
                    result["analysis"] = self._post_sync_analysis(project_id, config, task)
            elif task["type"] == "align_recordings":
                self._update(config, task_id, stage="sync", message="正在重新对齐同期录音")
                from .multicam_sync_engine import run_recording_alignment_only

                result = run_recording_alignment_only(
                    config,
                    self._task_message_reporter(config, task_id),
                    progress=lambda done, total: self._update(
                        config, task_id, progress={"done": done, "total": total}
                    ),
                    cancel_requested=lambda: self._cancel_requested(config, task_id),
                    workspace_id=self.workspace_id,
                    project_id=project_id,
                    sync_task_id=task_id,
                )
            elif task["type"] == "incremental_analyze":
                self._update(config, task_id, stage="analysis")
                affected = set(str(value) for value in task.get("affected_group_ids", []) if value)
                result = analyze(
                    config,
                    affected or None,
                    cancelled=lambda: self._cancel_requested(config, task_id),
                    workspace_id=self.workspace_id,
                    project_id=project_id,
                )["index"]["stats"]
                result["affected_group_ids"] = sorted(affected)
                result["automation"] = resolve_project(config)["summary"]
            elif task["type"] == "auto_resolve":
                self._update(config, task_id, stage="resolve")
                automation = resolve_project(config)
                result = {"automation": automation["summary"], "model": automation.get("model", {})}
            elif task["type"] == "transcribe":
                self._update(config, task_id, stage="asr")
                result = self._transcribe(config, task)
                if result.get("cancelled"):
                    self._update(config, task_id, status="cancelled", stage="cancelled", result=result, message="任务已取消")
                    return
                if result.get("scope") == "project_takes":
                    pass
                elif result.get("transcribed") and _analysis_inputs_available(config):
                    self._update(config, task_id, stage="analysis")
                    affected = set(str(value) for value in task.get("affected_group_ids", []) if value)
                    result["analysis"] = analyze(
                        config,
                        affected or None,
                        cancelled=lambda: self._cancel_requested(config, task_id),
                        workspace_id=self.workspace_id,
                        project_id=project_id,
                    )["index"]["stats"]
                    result["automation"] = resolve_project(config)["summary"]
                elif result.get("transcribed"):
                    result["analysis_deferred"] = True
                    result["analysis_deferred_reason"] = "当前设备没有可用项目源/同步产物；转写缓存已写入，可由Host后续分析"
            elif task["type"] == "evidence_extract":
                self._update(config, task_id, stage="evidence")
                result = self._extract_evidence(config, task)
            else:
                raise ValueError(f"不支持的任务类型: {task['type']}")
            self._update(config, task_id, status="completed", stage="completed", result=result, message="任务完成")
        except ResourceCancelled as error:
            self._update(
                config,
                task_id,
                status="cancelled",
                stage="cancelled",
                message=str(error).strip() or "任务已取消",
            )
        except Exception as error:
            self._update(config, task_id, status="failed", stage="failed", error=str(error), message="任务失败")
        finally:
            self._threads.pop(task_id, None)

    def _prepare_scene_interval(self, project_id, config, task):
        from .scene_interval_prepare import prepare_selected, bounded_probe
        from .media_identity import DeviceMediaStore, device_state_dir
        cancel = lambda: self._cancel_requested(config, task["task_id"])
        self._update(config, task["task_id"], stage="source_descriptor", message="核对选定原片区间")
        return prepare_selected(config, self.workspace_id, project_id, task["targets"],
            DeviceMediaStore(), device_state_dir(), probe=lambda path: bounded_probe(path, cancelled=cancel), cancelled=cancel)

    def _prepare_project(self, project_id: str, config: ProjectConfig, task: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        if config.is_media_directory:
            self._update(config, task["task_id"], stage="sync", message="开始多机位音频同步")
            result["sync"] = run_multicam_sync(
                config,
                lambda text: self._update(config, task["task_id"], message=text),
                progress=lambda done, total: self._update(
                    config, task["task_id"], progress={"done": done, "total": total}
                ),
                cancel_requested=lambda: self._cancel_requested(config, task["task_id"]),
                sync_context=(self.workspace_id, project_id, str(task["task_id"])),
            )
            if self._cancel_requested(config, task["task_id"]):
                return {**result, "cancelled": True}
        if not _analysis_inputs_available(config):
            raise ValueError("项目源输入不完整，无法执行自动准备")
        self._update(config, task["task_id"], stage="analysis", message="开始 MLX/ASR 与剧本匹配")
        analysis = analyze(
            config,
            cancelled=lambda: self._cancel_requested(config, task["task_id"]),
            workspace_id=self.workspace_id,
            project_id=project_id,
        )
        result["analysis"] = analysis["index"]["stats"]
        if self._cancel_requested(config, task["task_id"]):
            return {**result, "cancelled": True}
        self._update(config, task["task_id"], stage="resolve", message="自动确认剧本归属并处理疑难 Take")
        automation = resolve_project(config)
        result["automation"] = automation["summary"]
        result["model"] = automation.get("model", {})
        return result

    def _transcribe_project_takes(
        self,
        config: ProjectConfig,
        task: dict[str, Any],
        index: dict[str, Any],
        requested_group_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        from .aligned_audio_asr import AlignedWavIndex
        from .asr_runtime import script_asr_prompt
        from .semantic_index import ProjectSemanticIndexer

        project_id = str(task.get("project_id", "") or "")
        task_id = str(task.get("task_id", "") or "")
        if not self.workspace_id:
            raise ValueError("任务缺少工作区身份，无法读取本机素材绑定")

        raw_groups = [g for g in index.get("groups", []) if isinstance(g, dict) and g.get("group_id")]
        if not raw_groups:
            raise ValueError("项目尚未生成 Take 分组索引，请先完成同步或导入素材")
        if requested_group_ids:
            wanted = {str(value) for value in requested_group_ids if str(value)}
            groups = [g for g in raw_groups if str(g.get("group_id")) in wanted]
            if not groups:
                raise ValueError("存在未知 group_id")
        else:
            groups = sorted(raw_groups, key=lambda item: (float(item.get("start", 0) or 0), str(item.get("group_id", ""))))

        runtime = ASRRuntime.from_config(config)
        if not runtime.enabled:
            raise ValueError("当前项目 ASR backend=cache，不能主动转写")
        runtime.cancelled = lambda: self._cancel_requested(config, task_id)
        store = TranscriptStore(config.transcript_dir)
        read_store = TranscriptStore(config.transcript_dir, create=False)

        device_store = DeviceMediaStore()
        snapshot = device_store.project_snapshot(self.workspace_id, project_id)
        aligned_wav_index = AlignedWavIndex.load(config, self.workspace_id, project_id, device_store, snapshot)
        priority = tuple(str(c).upper() for c in (getattr(config, "asr_camera_priority", ("B", "C", "A")) or ("B", "C", "A")))
        camera_rank = {cam: idx for idx, cam in enumerate(priority)}

        total_takes = len(groups)
        cached_group_ids: list[str] = []
        missing_media_takes = 0
        # Deduplicate physical files shared across split Takes so each physical source is transcribed once.
        # Each entry stores: (dedup_key, clip, covered_groups, master_start, master_end)
        pending_clips: list[list[Any]] = []
        key_to_slot: dict[str, int] = {}

        for group in groups:
            group_id = str(group.get("group_id", ""))
            members = [m for m in group.get("members", []) if isinstance(m, dict)]
            members.sort(
                key=lambda row: (
                    camera_rank.get(str(row.get("camera", "") or "").upper(), 99),
                    -float(row.get("duration", 0) or 0),
                    str(row.get("clip_id", "") or ""),
                )
            )
            already_cached = False
            chosen_clip: Clip | None = None
            for member in members:
                media_path = device_store.resolve_from_snapshot(snapshot, member)
                probe_clip = _clip_from_index(member, media_path or str(member.get("media_path", "") or ""))
                cached = read_store.load(probe_clip, require_identity=True)
                if cached is not None and not cached.error:
                    already_cached = True
                    break
                if chosen_clip is None and media_path:
                    chosen_clip = probe_clip
            if already_cached:
                cached_group_ids.append(group_id)
                continue
            if chosen_clip is None:
                missing_media_takes += 1
                continue
            dedup_key = chosen_clip.media_id or chosen_clip.clip_id
            file_master_start = max(0.0, float(chosen_clip.timeline_start) - float(chosen_clip.source_start))
            file_master_end = max(
                float(chosen_clip.timeline_end),
                file_master_start + float(chosen_clip.source_end or (chosen_clip.source_start + chosen_clip.duration)),
            )
            if dedup_key in key_to_slot:
                slot = pending_clips[key_to_slot[dedup_key]]
                slot[2].append(group_id)
                slot[3] = min(slot[3], file_master_start)
                slot[4] = max(slot[4], file_master_end)
            else:
                key_to_slot[dedup_key] = len(pending_clips)
                pending_clips.append([dedup_key, chosen_clip, [group_id], file_master_start, file_master_end])

        done_takes = len(cached_group_ids)
        wav_hint = "（优先使用已对齐无线麦 WAV）" if aligned_wav_index.available else ""
        self._update(
            config,
            task_id,
            stage="asr",
            progress={"done": done_takes, "total": total_takes},
            message=f"准备转写 {total_takes - done_takes} 个 Take{wav_hint}（已缓存 {done_takes}/{total_takes}）",
        )

        def _flush_speech_index(group_batch: list[str]) -> None:
            if not group_batch:
                return
            try:
                ProjectSemanticIndexer(self.workspace_id, project_id, config).refresh(
                    group_ids=list(dict.fromkeys(group_batch)),
                    sources=["speech"],
                )
            except Exception:
                pass

        # Ensure previously cached transcripts are searchable immediately.
        if cached_group_ids:
            _flush_speech_index(cached_group_ids)

        prompt = script_asr_prompt(config.script)
        completed: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []
        batch_groups: list[str] = []
        newly_done_takes = 0
        aligned_wav_clips = 0

        with tempfile.TemporaryDirectory(prefix="mirrororder_aligned_asr_") as wav_temp_root:
            wav_temp_dir = Path(wav_temp_root)
            for _dedup_key, clip, covered_groups, master_start, master_end in pending_clips:
                if self._cancel_requested(config, task_id):
                    _flush_speech_index(batch_groups)
                    return {
                        "scope": "project_takes",
                        "transcribed": completed,
                        "newly_transcribed_takes": newly_done_takes,
                        "aligned_wav_clips": aligned_wav_clips,
                        "cached_takes": len(cached_group_ids),
                        "missing_media_takes": missing_media_takes,
                        "failed_count": len(failed),
                        "total_takes": total_takes,
                        "cancelled": True,
                        "device_local_media": True,
                        "asr": runtime.public(),
                    }
                prepared_audio = None
                try:
                    if aligned_wav_index.available and master_end > master_start:
                        prepared_audio = aligned_wav_index.prepare_window_wav(
                            master_start,
                            master_end,
                            wav_temp_dir,
                        )
                    target_clip = replace(clip, media_path=str(prepared_audio.wav_path)) if prepared_audio else clip
                    transcript = runtime.transcribe(target_clip, store, prompt)
                    if prepared_audio is not None:
                        aligned_wav_clips += 1
                        track_tag = ",".join(prepared_audio.tracks)
                        tagged_backend = f"{transcript.backend} [aligned_wav:{track_tag}]"
                        raw_segments = [
                            {"start": seg.start, "end": seg.end, "text": seg.text}
                            for seg in transcript.segments
                        ]
                        store.write(clip, transcript.text, raw_segments, backend=tagged_backend, error=transcript.error)
                    completed.append({
                        "clip_id": clip.clip_id,
                        "media_id": clip.media_id,
                        "group_ids": covered_groups,
                        "has_text": bool(transcript.text.strip()),
                        "audio_source": "aligned_wav" if prepared_audio is not None else "camera_audio",
                        **({"audio_tracks": list(prepared_audio.tracks)} if prepared_audio is not None else {}),
                    })
                    batch_groups.extend(covered_groups)
                    newly_done_takes += len(covered_groups)
                except ResourceCancelled:
                    _flush_speech_index(batch_groups)
                    return {
                        "scope": "project_takes",
                        "transcribed": completed,
                        "newly_transcribed_takes": newly_done_takes,
                        "aligned_wav_clips": aligned_wav_clips,
                        "cached_takes": len(cached_group_ids),
                        "missing_media_takes": missing_media_takes,
                        "failed_count": len(failed),
                        "total_takes": total_takes,
                        "cancelled": True,
                        "device_local_media": True,
                        "asr": runtime.public(),
                    }
                except Exception as error:
                    failed.append({"clip_id": clip.clip_id, "error": str(error)[:200]})
                finally:
                    if prepared_audio is not None:
                        prepared_audio.wav_path.unlink(missing_ok=True)
                done_takes += len(covered_groups)
                source_suffix = f" · 对齐 WAV {aligned_wav_clips}" if aligned_wav_clips else ""
                self._update(
                    config,
                    task_id,
                    progress={"done": min(done_takes, total_takes), "total": total_takes},
                    message=f"已转写 {min(done_takes, total_takes)}/{total_takes} 个 Take（本轮新增 {newly_done_takes}{source_suffix}）",
                )
                if len(batch_groups) >= 8:
                    _flush_speech_index(batch_groups)
                    batch_groups.clear()

        _flush_speech_index(batch_groups)
        return {
            "scope": "project_takes",
            "transcribed": completed,
            "newly_transcribed_takes": newly_done_takes,
            "aligned_wav_clips": aligned_wav_clips,
            "cached_takes": len(cached_group_ids),
            "missing_media_takes": missing_media_takes,
            "failed_count": len(failed),
            "total_takes": total_takes,
            "cancelled": False,
            "device_local_media": True,
            "asr": runtime.public(),
        }

    def _transcribe(self, config: ProjectConfig, task: dict[str, Any]) -> dict[str, Any]:
        targets = task.get("targets", {}) if isinstance(task.get("targets"), dict) else {}
        scope = str(targets.get("scope", "") or "").strip()
        clip_ids = targets.get("clip_ids", [])
        group_ids = targets.get("group_ids", [])
        index = _read_json(config.output_dir / "material_index.json", {})
        if not isinstance(index, dict):
            raise ValueError("项目尚未生成素材索引")
        if scope == "project_takes" or (not clip_ids and (isinstance(group_ids, list) and group_ids or not targets)):
            return self._transcribe_project_takes(
                config,
                task,
                index,
                requested_group_ids=[str(v) for v in group_ids if str(v)] if isinstance(group_ids, list) and group_ids else None,
            )
        if not isinstance(clip_ids, list) or not clip_ids:
            raise ValueError("transcribe 需要非空 clip_ids")
        requested = {str(value) for value in clip_ids if str(value)}
        if len(requested) > 12:
            raise ValueError("一次最多转写12条素材")
        by_id = {str(item.get("clip_id")): item for item in index.get("clips", []) if isinstance(item, dict) and item.get("clip_id")}
        unknown = requested - set(by_id)
        if unknown:
            raise ValueError("存在未知 clip_id")

        device_store = DeviceMediaStore()
        if not self.workspace_id:
            raise ValueError("任务缺少工作区身份，无法读取本机素材绑定")
        snapshot = device_store.project_snapshot(self.workspace_id, str(task.get("project_id", "")))
        selected: list[Clip] = []
        missing_local: list[str] = []
        for clip_id in requested:
            item = by_id[clip_id]
            # DeviceMediaStore is the authority for both moved FCPXML assets
            # and the first/original locator.  Its resolver verifies the M_
            # content hash, so a stale shared-artifact path cannot be used as a
            # silent ASR fallback when it now points at replacement bytes.
            media_path = device_store.resolve_from_snapshot(snapshot, item)
            if not media_path:
                missing_local.append(clip_id)
                continue
            selected.append(_clip_from_index(item, media_path))
        if missing_local:
            raise ValueError("当前设备未定位素材：" + ", ".join(sorted(missing_local)))

        runtime = ASRRuntime.from_config(config)
        if not runtime.enabled:
            raise ValueError("当前项目 ASR backend=cache，不能主动转写")
        runtime.cancelled = lambda: self._cancel_requested(config, task["task_id"])
        store = TranscriptStore(config.transcript_dir)
        completed = []
        for clip in selected:
            if self._cancel_requested(config, task["task_id"]):
                return {"transcribed": completed, "cancelled": True, "asr": runtime.public()}
            transcript = runtime.transcribe(clip, store, "")
            completed.append({"clip_id": clip.clip_id, "media_id": clip.media_id, "has_text": bool(transcript.text.strip())})
            self._update(
                config,
                task["task_id"],
                progress={"done": len(completed), "total": len(selected)},
                message=f"已转写 {len(completed)}/{len(selected)} 条素材",
            )
        return {"transcribed": completed, "cancelled": False, "device_local_media": True, "asr": runtime.public()}

    @staticmethod
    def _affected_group_ids(config: ProjectConfig, targets: dict[str, Any]) -> list[str]:
        group_ids = targets.get("group_ids", [])
        clip_ids = targets.get("clip_ids", [])
        if not isinstance(group_ids, list) or not isinstance(clip_ids, list):
            raise ValueError("任务目标格式无效")
        if not group_ids and not clip_ids:
            return []
        index = _read_json(config.output_dir / "material_index.json", {})
        if not isinstance(index, dict):
            raise ValueError("项目尚未生成素材索引")
        groups = {str(item.get("group_id")): item for item in index.get("groups", []) if isinstance(item, dict) and item.get("group_id")}
        unknown_groups = {str(value) for value in group_ids if str(value)} - set(groups)
        if unknown_groups:
            raise ValueError("存在未知 group_id")
        clip_to_groups: dict[str, set[str]] = {}
        for group_id, group in groups.items():
            for member in group.get("members", []):
                if isinstance(member, dict) and member.get("clip_id"):
                    clip_to_groups.setdefault(str(member["clip_id"]), set()).add(group_id)
        affected = {str(value) for value in group_ids if str(value)}
        for clip_id in {str(value) for value in clip_ids if str(value)}:
            if clip_id not in clip_to_groups:
                raise ValueError("存在未知 clip_id")
            affected.update(clip_to_groups[clip_id])
        return sorted(affected)

    def _extract_evidence(self, config: ProjectConfig, task: dict[str, Any]) -> dict[str, Any]:
        group_ids = task.get("targets", {}).get("group_ids", [])
        if not isinstance(group_ids, list) or not group_ids:
            raise ValueError("evidence_extract 需要非空 group_ids")
        index = _read_json(config.output_dir / "material_index.json", {})
        matches = _read_json(config.output_dir / "matches.json", {})
        groups = {str(item.get("group_id")): item for item in index.get("groups", []) if isinstance(item, dict) and item.get("group_id")} if isinstance(index, dict) else {}
        result = []
        for group_id in group_ids:
            group = groups.get(str(group_id))
            if not group:
                raise ValueError("存在未知 group_id")
            row = matches.get("groups", {}).get(str(group_id), {}) if isinstance(matches, dict) else {}
            result.append({
                "group_id": group_id,
                "members": group.get("members", []),
                "candidates": row.get("candidates", []),
                "source_range": {"start": group.get("start"), "end": group.get("end")},
            })
        return {"evidence": result}

    def _update(
        self,
        config: ProjectConfig,
        task_id: str,
        status: str | None = None,
        stage: str | None = None,
        progress: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        error: str = "",
        message: str = "",
    ) -> None:
        with self._lock, _file_lock(self._path(config)):
            payload = self._load(config)
            task = self._task(payload, task_id)
            if status == "running" and task.get("status") == "cancelled":
                return
            # Cancellation is a durable terminal decision.  A long-running
            # stage can finish after cancel() has persisted the request; do
            # not let its unconditional completion update resurrect the task
            # as completed.
            if status == "completed" and (
                task.get("status") == "cancelled" or task.get("cancel_requested")
            ):
                status = "cancelled"
                stage = "cancelled"
                # A late completion callback must not publish a successful
                # result alongside the durable cancelled state.
                result = None
                message = "任务已取消"
            if status:
                task["status"] = status
                if status == "running":
                    task["started_at"] = task["started_at"] or _now()
                if status in {"completed", "failed", "cancelled"}:
                    task["completed_at"] = _now()
            if stage:
                task["stage"] = stage
            if progress is not None:
                task["progress"] = progress
            if result is not None:
                task["result"] = result
            if error:
                task["error"] = error
            if message:
                task["message"] = str(message)[:500]
                task.setdefault("logs", []).append(f"{_now()} {message}")
                if len(task["logs"]) > _MAX_TASK_LOGS:
                    del task["logs"][:-_MAX_TASK_LOGS]
            task["updated_at"] = _now()
            self._save(config, payload)

    @staticmethod
    def _task(payload: dict[str, Any], task_id: str) -> dict[str, Any]:
        for task in payload["tasks"]:
            if task.get("task_id") == task_id:
                return task
        raise KeyError(task_id)
