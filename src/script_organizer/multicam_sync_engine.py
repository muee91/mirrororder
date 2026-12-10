from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import os
from queue import Empty, Queue
import signal
import shutil
import subprocess
import sys
from pathlib import Path
from string import ascii_uppercase
from threading import Thread
from time import monotonic
from typing import Any, Callable
from uuid import uuid4

from .config import ProjectConfig
from .media_reader import infer_camera_label
from .media_role_store import MediaRoleStore
from .media_identity import _atomic_json
from .recording_inventory import discover_recordings, recording_diagnostics
from .resource_scheduler import ResourceCancelled


class MulticamSyncUnavailable(RuntimeError):
    pass


_REQUIRED_SCRIPTS = (
    "project_config.py",
    "make_index.py",
    "extract_parallel.py",
    "sync.py",
    "compress_gaps.py",
    "build_fcpxml.py",
    "build_capcut_fcpxml.py",
    "build_capcut_draft_31.py",
    "build_pr_xml.py",
    "validate_fcpxml.py",
    "validate_capcut_draft.py",
)
_REQUIRED_FILES = _REQUIRED_SCRIPTS + ("capcut_draft_schema.json",)
_MEDIA_SUFFIXES = {".mp4", ".mov", ".mxf", ".mts", ".3gp", ".mpg", ".mpeg"}


def _engine_candidates() -> list[Path]:
    result: list[Path] = []
    env = os.environ.get("MIRRORORDER_MULTICAM_SYNC_ROOT", "").strip()
    if env:
        result.append(Path(env).expanduser())
    module = Path(__file__).resolve()
    for parent in module.parents:
        result.extend([parent / "multicam-audio-sync", parent / "vendor" / "multicam-audio-sync"])
    seen: set[str] = set()
    unique = []
    for path in result:
        key = str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _valid_engine(path: Path) -> bool:
    root = path / "scripts"
    return all((root / name).is_file() for name in _REQUIRED_FILES)


def _check_prerequisites() -> None:
    missing_commands = [name for name in ("ffmpeg", "ffprobe") if shutil.which(name) is None]
    missing_modules = [name for name in ("numpy", "pandas", "scipy") if importlib.util.find_spec(name) is None]
    if not missing_commands and not missing_modules:
        return
    details = []
    if missing_commands:
        details.append("缺少命令: " + ", ".join(missing_commands))
    if missing_modules:
        details.append("缺少 Python 模块: " + ", ".join(missing_modules))
    raise MulticamSyncUnavailable(
        "多机位同步环境未就绪（" + "；".join(details) + "）。"
        "请安装 FFmpeg，并按 vendor/multicam-audio-sync/requirements.txt 安装第一方同步引擎依赖。"
    )


def _resolve_engine() -> tuple[Path, str]:
    for candidate in _engine_candidates():
        if _valid_engine(candidate):
            resolved = candidate.resolve()
            return resolved, str(resolved)
    raise MulticamSyncUnavailable(
        "未找到镜序内置的第一方 multicam-audio-sync。请检查 App runtime 或 "
        "repo vendor/multicam-audio-sync；开发时可显式设置 MIRRORORDER_MULTICAM_SYNC_ROOT。"
    )


def _engine_origin(path: Path) -> str:
    override = os.environ.get("MIRRORORDER_MULTICAM_SYNC_ROOT", "").strip()
    if override and path == Path(override).expanduser().resolve():
        return "development-override"
    normalized = str(path)
    if "/Contents/Resources/runtime/" in normalized:
        return "app-bundled"
    return "workspace-first-party"


def _terminate_process_tree(process: subprocess.Popen[str], grace_seconds: float = 2.0) -> None:
    """Stop only the subprocess tree created for one vendor stage.

    Vendor scripts may spawn ffmpeg/ffprobe descendants. Killing only the Python
    wrapper leaves those children consuming CPU and disk after the user presses
    Cancel. Each stage is therefore started in its own process group/session and
    cancellation targets that group, never a process name shared with unrelated
    applications.
    """
    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True,
                text=True,
                timeout=max(1.0, grace_seconds),
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            try:
                process.kill()
            except OSError:
                pass
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            try:
                process.terminate()
            except OSError:
                pass

    try:
        process.wait(timeout=max(0.25, grace_seconds))
        return
    except subprocess.TimeoutExpired:
        pass

    if os.name == "nt":
        try:
            process.kill()
        except OSError:
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                process.kill()
            except OSError:
                pass
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        pass


def _run(
    script_dir: Path,
    script: str,
    args: list[str],
    log: Callable[[str], None] | None = None,
    timeout: int = 60 * 60 * 6,
    config_path: Path | None = None,
    cancel_requested: Callable[[], bool] | None = None,
    idle_heartbeat_interval: float = 15.0,
) -> str:
    command = [sys.executable, str(script_dir / script), *args]
    environment = os.environ.copy()
    if config_path is not None:
        environment["MIRRORORDER_MULTICAM_CONFIG"] = str(config_path)
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
    process = subprocess.Popen(
        command,
        cwd=script_dir,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=os.name != "nt",
        creationflags=creationflags,
    )
    output: Queue[str | None] = Queue()
    lines: list[str] = []

    def read_output() -> None:
        try:
            assert process.stdout is not None
            for raw in process.stdout:
                output.put(raw.rstrip())
        finally:
            output.put(None)

    reader = Thread(target=read_output, daemon=True, name=f"multicam-output-{process.pid}")
    reader.start()
    deadline = monotonic() + max(0.1, float(timeout))
    next_cancel_check = 0.0
    reader_done = False
    next_heartbeat = monotonic() + max(0.1, idle_heartbeat_interval)
    try:
        while True:
            now = monotonic()
            if cancel_requested is not None and now >= next_cancel_check:
                # The callback reads durable task state. A verbose validator
                # must not turn each output line into a whole-file disk read.
                next_cancel_check = now + 0.25
                if cancel_requested():
                    _terminate_process_tree(process)
                    raise ResourceCancelled(f"多机位同步已取消 · {script}")
            remaining = deadline - now
            if remaining <= 0:
                _terminate_process_tree(process)
                raise subprocess.TimeoutExpired(command, timeout)
            try:
                item = output.get(timeout=min(0.1, remaining))
            except Empty:
                item = ""
            if item is None:
                reader_done = True
            elif item:
                lines.append(item)
                if log:
                    log(item[-500:])
                next_heartbeat = monotonic() + max(0.1, idle_heartbeat_interval)
            elif not reader_done and monotonic() >= next_heartbeat and process.poll() is None:
                # A quiet subprocess can be alive for many minutes. This is an
                # explicit *liveness* event, not a made-up media progress tick.
                if log:
                    log(f"{script} 子进程仍在运行，暂无新输出（心跳，不代表处理进度）")
                next_heartbeat = monotonic() + max(0.1, idle_heartbeat_interval)
            if process.poll() is not None and reader_done:
                break
        return_code = process.wait(timeout=1)
    except BaseException:
        if process.poll() is None:
            _terminate_process_tree(process)
        raise
    finally:
        reader.join(timeout=1)
        if process.stdout is not None:
            try:
                process.stdout.close()
            except OSError:
                pass
    if cancel_requested is not None and cancel_requested():
        raise ResourceCancelled(f"多机位同步已取消 · {script}")
    if return_code != 0:
        tail = "\n".join(lines[-20:])
        raise RuntimeError(f"{script} 失败 (exit {return_code})\n{tail}")
    return "\n".join(lines)


def _days_from_index(work: Path) -> list[str]:
    index_path = work / "index.tsv"
    days = []
    with index_path.open(encoding="utf-8") as handle:
        for row in csv.reader(handle, delimiter="\t"):
            if len(row) >= 2 and row[1] not in days:
                days.append(row[1])
    if not days:
        raise RuntimeError("同步索引没有发现拍摄天/素材组")
    return days


def _camera_counts_from_index(work: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    with (work / "index.tsv").open(encoding="utf-8", newline="") as handle:
        for row in csv.reader(handle, delimiter="\t"):
            if len(row) >= 5:
                label = row[2].strip() or "?"
                counts[label] = counts.get(label, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: (item[0] == "?", item[0])))


def _has_media(path: Path) -> bool:
    try:
        return any(item.is_file() and item.suffix.lower() in _MEDIA_SUFFIXES for item in path.iterdir())
    except OSError:
        return False


def _looks_like_camera_dir(path: Path, patterns: dict[str, str] | None = None) -> bool:
    return path.is_dir() and infer_camera_label(path.name, patterns) != "?" and _has_media(path)


def _has_day_layout(source: Path, patterns: dict[str, str] | None = None) -> bool:
    try:
        for day in source.iterdir():
            if not day.is_dir() or day.name.startswith("."):
                continue
            try:
                if any(_looks_like_camera_dir(child, patterns) for child in day.iterdir() if child.is_dir()):
                    return True
            except OSError:
                continue
    except OSError:
        return False
    return False


def _clear_link_target(path: Path) -> None:
    """Remove a staging entry without ever deleting the linked source tree."""
    if path.is_symlink() or path.is_file():
        path.unlink()
        return
    if not path.exists():
        return
    # On Python 3.11+ Windows, rmtree removes a directory junction itself and
    # does not recurse into the junction target. On POSIX this branch is only
    # used for a real staging directory created by MirrorOrder.
    shutil.rmtree(path)


def _link_directory(link: Path, target: Path) -> str:
    """Create an unprivileged directory link for the normalized sync view.

    POSIX uses a normal symlink. Windows uses an NTFS directory junction, which
    does not require Developer Mode or Administrator elevation and can point to
    another local volume. No media bytes are copied.
    """
    target = target.expanduser().resolve()
    if not target.is_dir():
        raise FileNotFoundError(f"同步目录不存在: {target}")
    link.parent.mkdir(parents=True, exist_ok=True)
    _clear_link_target(link)
    if os.name != "nt":
        link.symlink_to(target, target_is_directory=True)
        return "symlink"

    result = subprocess.run(
        ["cmd", "/d", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0 or not link.exists():
        detail = (result.stderr or result.stdout or "mklink /J failed").strip()
        raise MulticamSyncUnavailable(
            "Windows 无法创建多机位同步目录 junction。镜序不会复制媒体作为降级方案。"
            f"请确认素材与项目位于本机可读文件系统。详情: {detail}"
        )
    return "junction"


def _prepare_media_base(
    source: Path,
    stage_root: Path,
    camera_patterns: dict[str, str] | None = None,
) -> tuple[Path, str]:
    """Accept day/camera and direct camera roots without copying media."""
    if _has_day_layout(source, camera_patterns):
        return source, "day-folders"
    try:
        direct_cameras = [
            item for item in source.iterdir()
            if _looks_like_camera_dir(item, camera_patterns)
        ]
        direct_media = [item for item in source.iterdir() if item.is_file() and item.suffix.lower() in _MEDIA_SUFFIXES]
    except OSError:
        direct_cameras = []
        direct_media = []
    if not direct_cameras and not direct_media:
        return source, "engine-detect"
    if stage_root.exists() or stage_root.is_symlink():
        _clear_link_target(stage_root)
    stage_root.mkdir(parents=True, exist_ok=True)
    # The engine wants a day directory. Link the whole source root as day1
    # instead of linking every camera/media item. This is both cheaper and avoids
    # Windows per-file symlink privileges while preserving the original layout.
    link_kind = _link_directory(stage_root / "day1", source)
    return stage_root, f"normalized-single-day-{link_kind}"


def _prepare_multiple_media_roots(
    roots: tuple[Path, ...],
    stage_root: Path,
    camera_patterns: dict[str, str] | None = None,
) -> tuple[Path, str, Path]:
    """Build a link-only engine view for several device-local roots."""
    if not roots:
        raise ValueError("媒体目录项目缺少本机素材根目录")
    if len(roots) == 1:
        base, layout = _prepare_media_base(roots[0], stage_root, camera_patterns)
        return base, layout, roots[0]
    if stage_root.exists() or stage_root.is_symlink():
        _clear_link_target(stage_root)
    stage_root.mkdir(parents=True, exist_ok=True)
    used_names: set[str] = set()
    day_index = 1
    link_kinds: set[str] = set()
    linked = 0
    for root in roots:
        if not root.is_dir():
            continue
        children = [
            child for child in root.iterdir()
            if child.is_dir() and not child.name.startswith(".")
        ]
        has_days = any(
            any(_looks_like_camera_dir(grandchild, camera_patterns) for grandchild in child.iterdir() if grandchild.is_dir())
            for child in children
            if child.is_dir()
        )
        if has_days:
            candidates = children
        else:
            candidates = [root]
        for candidate in candidates:
            name = candidate.name or f"day{day_index}"
            while name in used_names:
                name = f"{candidate.name}-{day_index}"
                day_index += 1
            used_names.add(name)
            target = stage_root / name
            if candidate == root:
                target = stage_root / f"day{day_index}"
                day_index += 1
            link_kinds.add(_link_directory(target, candidate))
            linked += 1
    if not linked:
        raise ValueError("选中的素材根目录没有可用于同步的内容")
    try:
        export_base = Path(os.path.commonpath([str(root.resolve()) for root in roots]))
    except ValueError as error:
        # Relative FCPXML media URLs cannot cross Windows drive letters. Do not
        # silently emit paths relative to an unrelated drive/root.
        raise MulticamSyncUnavailable(
            "多个素材根目录没有共同的本机路径基准（常见于 Windows 跨盘符）。"
            "当前相对路径 FCPXML 导出无法安全表示这种布局；请先将本次同步素材放到同一盘符/共同根目录。"
        ) from error
    layout_kind = "+".join(sorted(link_kinds)) or "link"
    return stage_root, f"normalized-multiple-roots-{layout_kind}", export_base


def _sync_media_roles(config: ProjectConfig) -> tuple[dict[str, dict[str, str]], list[str], dict[str, int]]:
    """Return path-free media-role facts needed only by the sync task.

    The vendor engine receives media_id -> {camera_override, source_role,
    sync_policy}; no device path, scene assignment, note, actor or review data is
    projected into its temporary config.
    """
    payload = MediaRoleStore(config.output_dir).load()
    rows = payload.get("media", {}) if isinstance(payload.get("media"), dict) else {}
    projected: dict[str, dict[str, str]] = {}
    camera_labels: set[str] = set()
    excluded = 0
    overridden = 0
    for media_id, raw in rows.items():
        if not isinstance(raw, dict) or not str(media_id).startswith("M_"):
            continue
        sync_policy = str(raw.get("sync_policy", "auto") or "auto")
        camera = str(raw.get("camera_override", "") or "").strip().upper()
        source_role = str(raw.get("source_role", "sync_camera") or "sync_camera")
        if sync_policy == "auto" and not camera and source_role == "sync_camera":
            continue
        projected[str(media_id)] = {
            "camera_override": camera,
            "source_role": source_role,
            "sync_policy": sync_policy,
        }
        if sync_policy == "exclude":
            excluded += 1
        if camera:
            overridden += 1
            if sync_policy != "exclude":
                camera_labels.add(camera)
    return projected, sorted(camera_labels), {
        "projected": len(projected),
        "excluded": excluded,
        "camera_overrides": overridden,
    }


def sync_cache_root(output_dir: Path) -> Path:
    return output_dir.parent / "cache" / "multicam-sync"


def _resolve_sync_cache_subdir(
    output_dir: Path,
    name: str,
    *,
    for_write: bool = False,
) -> Path:
    canonical = sync_cache_root(output_dir) / name
    legacy = output_dir / ".multicam-sync" / "work" / name
    if for_write:
        if legacy.exists() and not legacy.is_symlink() and not canonical.exists():
            canonical.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.replace(legacy, canonical)
            except OSError:
                return canonical
        return canonical
    if canonical.exists():
        return canonical
    if legacy.exists():
        return legacy
    return canonical


def resolve_sync_audio_dir(output_dir: Path, *, for_write: bool = False) -> Path:
    return _resolve_sync_cache_subdir(output_dir, "audio", for_write=for_write)


def resolve_recording_fingerprints_dir(output_dir: Path, *, for_write: bool = False) -> Path:
    return _resolve_sync_cache_subdir(output_dir, "recording-fingerprints", for_write=for_write)


def purge_sync_audio_cache(config: ProjectConfig) -> dict[str, Any]:
    """Remove rebuildable sync audio/fingerprint caches while keeping sync master intact."""
    output_dir = config.output_dir
    targets = [
        sync_cache_root(output_dir) / "audio",
        sync_cache_root(output_dir) / "recording-fingerprints",
        output_dir / ".multicam-sync" / "work" / "audio",
        output_dir / ".multicam-sync" / "work" / "recording-fingerprints",
    ]
    reclaimed = 0
    removed: list[str] = []
    for target in targets:
        if not target.exists() and not target.is_symlink():
            continue
        if target.is_symlink():
            target.unlink(missing_ok=True)
            removed.append(str(target))
            continue
        for root, _, files in os.walk(target):
            for fname in files:
                try:
                    reclaimed += (Path(root) / fname).stat().st_size
                except OSError:
                    pass
        shutil.rmtree(target, ignore_errors=True)
        removed.append(str(target))
    cache_root = sync_cache_root(output_dir)
    if cache_root.is_dir() and not any(cache_root.iterdir()):
        cache_root.rmdir()
    return {
        "reclaimed_bytes": reclaimed,
        "removed_paths": removed,
        "kept_sync_master": True,
    }


def _write_config(
    config_path: Path,
    base: Path,
    export_base: Path,
    work: Path,
    output: Path,
    project_name: str,
    out_name: str,
    camera_patterns: dict[str, str] | None = None,
    media_roles: dict[str, dict[str, str]] | None = None,
    camera_labels: list[str] | None = None,
    audio_cache: Path | None = None,
) -> None:
    payload = {
        "BASE": str(base),
        "WORK": str(work),
        "OUT_DIR": str(output),
        "manual": {
            "project_name": project_name,
            "out_name": out_name,
            "export_base": str(export_base),
            "camera_patterns": dict(camera_patterns or {}),
            "media_roles": dict(media_roles or {}),
            "camera_labels": list(camera_labels or []),
        },
    }
    if audio_cache is not None:
        payload["AUDIO_CACHE"] = str(audio_cache)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _refresh_analysis_reference(link: Path, target: Path) -> tuple[Path, str]:
    """Preserve relative-URL semantics while keeping the legacy alias when safe.

    A copied or hard-linked FCPXML would be byte-identical but resolve relative
    media URLs against the wrong directory. Therefore Windows without symlink
    capability falls back to the real delivery XML path instead of duplicating
    the file under the project output directory.
    """
    link.parent.mkdir(parents=True, exist_ok=True)
    if link.is_symlink() or link.exists():
        _clear_link_target(link)
    try:
        link.symlink_to(target.resolve())
        return link, "symlink"
    except OSError:
        if os.name == "nt":
            return target.resolve(), "delivery-source"
        raise RuntimeError(
            "无法创建项目内部 synchronized.fcpxml 链接；为避免相对素材路径基准错误，"
            "镜序不会复制一份到其他目录。请确认项目磁盘支持符号链接。"
        )


def _collect_video_signature(roots: tuple[Path, ...]) -> tuple[set[Path], str]:
    """Fingerprint every non-excluded video file across media roots for incremental sync reuse."""
    entries: list[tuple[str, int, int]] = []
    paths: set[Path] = set()
    skip_dirs = {"交付", ".multicam-sync", "__pycache__", ".git", ".Trash"}
    for root in roots:
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(
                d for d in dirnames
                if not d.startswith(".") and d not in skip_dirs and not d.startswith("MirrorOrder")
            )
            base = Path(dirpath)
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                candidate = base / fname
                if candidate.suffix.lower() not in _MEDIA_SUFFIXES:
                    continue
                try:
                    resolved = candidate.resolve(strict=True)
                    stat = resolved.stat()
                except OSError:
                    continue
                if resolved in paths:
                    continue
                paths.add(resolved)
                entries.append((str(resolved), int(stat.st_size), int(stat.st_mtime_ns)))
    entries.sort()
    digest = hashlib.sha256(json.dumps(entries, ensure_ascii=False).encode("utf-8")).hexdigest()
    return paths, digest


_SYNC_ENGINE_VERSION = "multicam_sync.v2_per_clip_refine"


def _can_reuse_synced_video_master(
    *,
    previous: dict[str, Any] | None,
    work: Path,
    config: ProjectConfig,
    compress_gaps: bool,
    camera_labels: dict[str, str],
    media_role_summary: dict[str, int],
    video_paths: set[Path],
    video_sig: str,
) -> bool:
    """Return True when existing synced video master matches current video files verbatim."""
    if not isinstance(previous, dict) or previous.get("status") != "completed":
        return False
    if previous.get("sync_engine_version") != _SYNC_ENGINE_VERSION:
        return False
    expected_gap = "common-video-gaps-compressed" if compress_gaps else "preserve-all-gaps"
    if previous.get("gap_policy") != expected_gap:
        return False
    cam_det = previous.get("camera_detection") or {}
    if list(cam_det.get("configured_patterns") or []) != sorted(config.camera_patterns):
        return False
    if dict(cam_det.get("manual_camera_labels") or {}) != dict(camera_labels):
        return False
    if int((previous.get("media_roles") or {}).get("excluded") or 0) != int(media_role_summary.get("excluded") or 0):
        return False
    fcpxml_str = str(previous.get("fcpxml") or "").strip()
    media_base_str = str(previous.get("normalized_media_base") or "").strip()
    days = previous.get("days") or []
    if not fcpxml_str or not media_base_str or not days:
        return False
    if not Path(fcpxml_str).is_file() or not Path(media_base_str).is_dir():
        return False
    media_base = Path(media_base_str)
    prev_paths: set[Path] = set()
    for day in days:
        raw_tsv = work / f"positions_{day}.tsv"
        comp_tsv = work / f"positions_{day}_compressed.tsv"
        if not raw_tsv.is_file() or not comp_tsv.is_file():
            return False
        if not previous.get("video_inventory_signature"):
            with raw_tsv.open(newline="", encoding="utf-8") as handle:
                for row in csv.DictReader(handle, delimiter="\t"):
                    try:
                        prev_paths.add((media_base / row["dir"] / row["file"]).resolve(strict=True))
                    except (KeyError, OSError):
                        return False
    if previous.get("video_inventory_signature"):
        return str(previous.get("video_inventory_signature")) == video_sig and bool(video_paths)
    return bool(video_paths) and prev_paths == video_paths


def run_multicam_sync(
    config: ProjectConfig,
    log: Callable[[str], None] | None = None,
    compress_gaps: bool = True,
    progress: Callable[[int, int], None] | None = None,
    cancel_requested: Callable[[], bool] | None = None,
    sync_context: tuple[str, str, str] | None = None,
) -> dict[str, Any]:
    def check_cancelled() -> None:
        if cancel_requested is not None and cancel_requested():
            raise ResourceCancelled("多机位同步已按请求取消")

    check_cancelled()
    roots = tuple(config.media_roots or ((config.media_root,) if config.media_root else ()))
    if not config.is_media_directory or not roots:
        if config.fcpxml and config.fcpxml.exists():
            return {"status": "skipped", "reason": "项目已有 FCPXML", "fcpxml": str(config.fcpxml)}
        raise ValueError("multicam_sync 只用于媒体目录项目")
    missing = [root for root in roots if not root.is_dir()]
    if missing:
        raise FileNotFoundError("素材目录不存在: " + "、".join(str(root) for root in missing))

    _check_prerequisites()
    check_cancelled()
    project_runtime = config.output_dir / ".multicam-sync"
    project_config = project_runtime / "config.json"
    work = config.output_dir / ".multicam-sync" / "work"
    stage = config.output_dir / ".multicam-sync" / "media-layout"
    report_dir = config.output_dir / "sync"
    report_path = report_dir / "sync_report.json"
    project_runtime.mkdir(parents=True, exist_ok=True)
    engine, engine_source = _resolve_engine()
    engine_origin = _engine_origin(engine)
    script_dir = engine / "scripts"
    work.mkdir(parents=True, exist_ok=True)
    report_dir.mkdir(parents=True, exist_ok=True)
    check_cancelled()
    media_roles, camera_labels, media_role_summary = _sync_media_roles(config)
    video_paths, video_sig = _collect_video_signature(roots)

    previous_report: dict[str, Any] | None = None
    if report_path.exists():
        loaded_prev = json.loads(report_path.read_text(encoding="utf-8"))
        if not isinstance(loaded_prev, dict):
            raise ValueError("已有同步报告无效，拒绝覆盖同步数据")
        previous_report = loaded_prev

    def emit(text: str) -> None:
        if log:
            log(text)

    def update_progress(done: int, total: int) -> None:
        if progress:
            progress(done, total)

    def run_stage(script: str, args: list[str]) -> str:
        check_cancelled()
        return _run(
            script_dir,
            script,
            args,
            emit,
            config_path=project_config,
            cancel_requested=cancel_requested,
        )

    reuse_video = _can_reuse_synced_video_master(
        previous=previous_report,
        work=work,
        config=config,
        compress_gaps=compress_gaps,
        camera_labels=camera_labels,
        media_role_summary=media_role_summary,
        video_paths=video_paths,
        video_sig=video_sig,
    )
    has_published_master = bool(
        previous_report
        and previous_report.get("status") == "completed"
        and (report_dir / "synchronized.fcpxml").is_file()
    )
    staging_work: Path | None = None
    active_work = work
    active_config = project_config
    staged_delivery_dir: Path | None = None
    committed = False

    def _promote_staged_work(src_dir: Path, dst_dir: Path) -> None:
        dst_dir.mkdir(parents=True, exist_ok=True)
        # Promote generated metadata and position tables atomically; keep shared audio cache intact.
        for item in list(dst_dir.glob("positions_*.tsv")):
            item.unlink(missing_ok=True)
        for item in sorted(src_dir.iterdir()):
            if item.name in {"audio", "recording-fingerprints"} or item.is_symlink():
                continue
            target = dst_dir / item.name
            if item.is_file():
                tmp_target = dst_dir / f".{item.name}.tmp.{os.getpid()}"
                shutil.copy2(item, tmp_target)
                os.replace(tmp_target, target)

    def _cleanup_staging() -> None:
        if staging_work is not None and staging_work.exists():
            for link_name in ("audio", "recording-fingerprints"):
                link_path = staging_work / link_name
                if link_path.is_symlink():
                    try:
                        link_path.unlink()
                    except OSError:
                        pass
            shutil.rmtree(staging_work, ignore_errors=True)
        if not committed and staged_delivery_dir is not None and staged_delivery_dir.exists():
            shutil.rmtree(staged_delivery_dir, ignore_errors=True)

    try:
        if reuse_video and previous_report is not None:
            emit("视频机位无变化，复用已同步视频轨并更新音轨与工程…")
            update_progress(1, 3)
            days = list(previous_report["days"])
            media_base = Path(str(previous_report["normalized_media_base"]))
            fcpxml = Path(str(previous_report["fcpxml"]))
            xml_delivery = fcpxml.parent
            delivery_version = str(previous_report.get("delivery_version") or xml_delivery.name)
            layout = str(previous_report.get("layout") or "reused")
            positions = [Path(p) for p in (previous_report.get("positions") or [])]
            analysis_path = Path(str(previous_report.get("analysis_fcpxml") or (report_dir / "synchronized.fcpxml")))
            analysis_reference_mode = str(previous_report.get("analysis_reference_mode") or "symlink")
            capcut = str(previous_report.get("capcut_fcpxml") or "")
            capcut_draft = str(previous_report.get("capcut_draft") or "")
            capcut_draft_validation = str(previous_report.get("capcut_draft_validation") or "")
            premiere = str(previous_report.get("premiere_xml") or "")
            camera_counts = dict((previous_report.get("camera_detection") or {}).get("camera_clip_counts") or {})
            total_steps = 3
            recording_local_paths: dict = {}
            recording_inventory = discover_recordings(
                roots,
                output=config.output_dir,
                roles=media_roles,
                check_cancelled=check_cancelled,
                local_paths=recording_local_paths,
            )
            inventory_diagnostics = recording_diagnostics(recording_inventory)
            for diagnostic in inventory_diagnostics:
                emit(diagnostic["message"])
            update_progress(2, 3)
        else:
            delivery_version = uuid4().hex
            xml_delivery = roots[0] / "交付" / f"同步-{delivery_version}"
            xml_delivery.mkdir(parents=True, exist_ok=False)
            staged_delivery_dir = xml_delivery
            if has_published_master:
                # Shadow staging: never mutate the active published master work/ until commit succeeds.
                staging_work = project_runtime / f"work-staging-{delivery_version[:12]}"
                staging_work.mkdir(parents=True, exist_ok=True)
                for shared_cache in ("audio", "recording-fingerprints"):
                    src_cache = work / shared_cache
                    if src_cache.is_dir():
                        try:
                            (staging_work / shared_cache).symlink_to(src_cache)
                        except OSError:
                            pass
                src_clocks = work / "recording_reference_clocks.json"
                if src_clocks.is_file():
                    shutil.copy2(src_clocks, staging_work / "recording_reference_clocks.json")
                active_work = staging_work
                active_config = staging_work / "config.json"

            media_base, layout, export_base = _prepare_multiple_media_roots(
                roots,
                stage,
                config.camera_patterns,
            )

            audio_cache_dir = resolve_sync_audio_dir(config.output_dir, for_write=True)
            resolve_recording_fingerprints_dir(config.output_dir, for_write=True)

            def write_builder_config(out_name: str, output: Path = xml_delivery) -> None:
                _write_config(
                    active_config,
                    media_base,
                    export_base,
                    active_work,
                    output,
                    config.name,
                    out_name,
                    config.camera_patterns,
                    media_roles,
                    camera_labels,
                    audio_cache=audio_cache_dir,
                )

            def run_staged(script: str, args: list[str]) -> str:
                check_cancelled()
                return _run(
                    script_dir,
                    script,
                    args,
                    emit,
                    config_path=active_config,
                    cancel_requested=cancel_requested,
                )

            write_builder_config("synchronized.fcpxml")
            emit(f"素材对齐算法引擎：项目内第一方（{engine_origin}）")
            emit(f"素材布局：{layout}")
            if media_role_summary["excluded"]:
                emit(f"辅助素材：{media_role_summary['excluded']} 条已标记为不参与同步")
            if media_role_summary["camera_overrides"]:
                emit(f"机位覆盖：{media_role_summary['camera_overrides']} 条人工机位标记")
            emit("盘点素材与时间码")
            update_progress(0, 1)
            run_staged("make_index.py", [])
            update_progress(1, 1)
            emit("提取同步音频缓存")
            workers = str(max(2, min(10, (os.cpu_count() or 4))))
            run_staged("extract_parallel.py", [workers])
            update_progress(2, 2)
            check_cancelled()
            days = _days_from_index(active_work)
            camera_counts = _camera_counts_from_index(active_work)
            emit("已识别机位：" + "、".join(f"{label} ({count})" for label, count in camera_counts.items() if label != "?"))
            if camera_counts.get("?"):
                emit(f"另有 {camera_counts['?']} 条视频未识别机位，单独显示在未分类轨道，不归入 A 机")
            total_steps = 2 + len(days) * 3 + 3
            update_progress(2, total_steps)
            recording_local_paths = {}
            recording_inventory = discover_recordings(roots, output=config.output_dir, roles=media_roles, check_cancelled=check_cancelled, local_paths=recording_local_paths)
            inventory_diagnostics = recording_diagnostics(recording_inventory)
            for diagnostic in inventory_diagnostics:
                emit(diagnostic["message"])
            positions = []
            for index, day in enumerate(days, start=1):
                emit(f"音频互相关同步 {day}")
                run_staged("sync.py", [day])
                update_progress(2 + (index - 1) * 3 + 1, total_steps)
                raw = active_work / f"positions_{day}.tsv"
                if not raw.exists():
                    raise RuntimeError(f"同步结果缺失: {raw}")
                compressed = active_work / f"positions_{day}_compressed.tsv"
                if compress_gaps:
                    emit(f"压缩全机停机间隙 {day}")
                    run_staged("compress_gaps.py", [str(raw)])
                else:
                    check_cancelled()
                    shutil.copyfile(raw, compressed)
                update_progress(2 + (index - 1) * 3 + 2, total_steps)
                if not compressed.exists():
                    raise RuntimeError(f"压缩后位置表缺失: {compressed}")
                positions.append(work / compressed.name)

            check_cancelled()
            emit("生成标准 FCPXML 1.8 多机位时间线（相对素材路径）")
            write_builder_config("synchronized.fcpxml")
            run_staged("build_fcpxml.py", [])
            update_progress(total_steps - 2, total_steps)
            fcpxml = xml_delivery / "synchronized.fcpxml"
            if not fcpxml.is_file():
                raise RuntimeError("同步完成但 synchronized.fcpxml 未生成")
            emit("校验 FCPXML 帧边界、素材引用与结构")
            run_staged("validate_fcpxml.py", [str(fcpxml), str(fcpxml.parent)])
            update_progress(total_steps - 1, total_steps)
            check_cancelled()
            analysis_path = report_dir / "synchronized.fcpxml"
            analysis_reference_mode = "pending"

            capcut = ""
            capcut_draft = ""
            capcut_draft_validation = ""
            premiere = ""
            if (script_dir / "build_capcut_fcpxml.py").is_file():
                try:
                    emit("生成标准 FCPXML 1.8 剪映兼容时间线（相对素材路径）")
                    write_builder_config("synchronized_final.fcpxml")
                    run_staged("build_capcut_fcpxml.py", [])
                    capcut_path = xml_delivery / "synchronized_capcut.fcpxml"
                    if capcut_path.is_file():
                        run_staged("validate_fcpxml.py", [str(capcut_path), str(capcut_path.parent)])
                        capcut = str(capcut_path)
                except ResourceCancelled:
                    raise
                except Exception as error:
                    emit(f"剪映 / CapCut FCPXML 可选生成失败：{error}")

            if (script_dir / "build_capcut_draft_31.py").is_file():
                try:
                    emit("生成剪映原生多机位草稿")
                    write_builder_config("synchronized.fcpxml")
                    run_staged("build_capcut_draft_31.py", [])
                    draft_path = xml_delivery / f"{config.name}_音频同步多机位_capcut_draft"
                    if draft_path.is_dir():
                        capcut_draft = str(draft_path)
                        emit("校验剪映多机位草稿结构")
                        run_staged("validate_capcut_draft.py", [str(draft_path), "--mode=raw"])
                        capcut_draft_validation = "passed"
                except ResourceCancelled:
                    raise
                except Exception as error:
                    capcut_draft_validation = f"failed: {error}"
                    emit(f"剪映多机位草稿可选生成或校验失败：{error}")

            if (script_dir / "build_pr_xml.py").is_file():
                try:
                    emit("生成 Premiere FCP7/xmeml v4 同步 XML")
                    write_builder_config("synchronized_premiere.xml")
                    run_staged("build_pr_xml.py", [])
                    premiere_path = xml_delivery / "synchronized_premiere.xml"
                    if premiere_path.is_file():
                        premiere = str(premiere_path)
                except ResourceCancelled:
                    raise
                except Exception as error:
                    emit(f"Premiere XML 可选生成失败：{error}")

        check_cancelled()
        report = {
            "status": "completed",
            "sync_engine_version": _SYNC_ENGINE_VERSION,
            "engine_source": "project-first-party",
            "engine_origin": engine_origin,
            "engine_execution": "staged_atomic" if staging_work is not None else "in_place",
            "external_skill_dependency": False,
            "media_root": str(roots[0]),
            "media_roots": [str(root) for root in roots],
            "video_inventory_signature": video_sig,
            "video_reused": reuse_video,
            "xml_delivery": str(xml_delivery),
            "delivery_version": delivery_version,
            "sync_task_id": sync_context[2] if sync_context else "",
            "normalized_media_base": str(media_base),
            "layout": layout,
            "days": days,
            "positions": [str(path) for path in positions],
            "fcpxml": str(fcpxml),
            "analysis_fcpxml": str(analysis_path),
            "analysis_reference_mode": analysis_reference_mode,
            "capcut_fcpxml": capcut,
            "capcut_draft": capcut_draft,
            "capcut_draft_validation": capcut_draft_validation,
            "premiere_xml": premiere,
            "media_reference_mode": "relative-to-xml",
            "source_kind": "media-directory",
            "gap_policy": "common-video-gaps-compressed" if compress_gaps else "preserve-all-gaps",
            "camera_detection": {
                "contract_version": "camera_detection.v2",
                "conventional": list(ascii_uppercase),
                "camera_clip_counts": camera_counts,
                "unknown_camera": "?",
                "video_only": True,
                "configured_patterns": sorted(config.camera_patterns),
                "manual_camera_labels": camera_labels,
            },
            "media_roles": {
                **media_role_summary,
                "paths_projected": False,
                "identity": "media_id",
            },
            "project_promoted_to_fcpxml": False,
        }
        report["recording_inventory"] = recording_inventory
        audio_diagnostics = inventory_diagnostics
        report["diagnostics"] = audio_diagnostics
        # A new video sync must not silently erase externally/manual confirmed audio.
        # Retain its old revision verbatim; the consumer must reject stale authority.
        report_path = report_dir / "sync_report.json"
        if report_path.exists():
            previous = json.loads(report_path.read_text(encoding="utf-8"))
            if not isinstance(previous, dict):
                raise ValueError("已有同步报告无效，拒绝覆盖录音证据")
            if "recording_alignment" in previous:
                report["recording_alignment"] = previous["recording_alignment"]
        from .recording_auto_alignment import auto_align_recordings
        prior_alignment = report.get("recording_alignment")
        try:
            alignment, auto_diagnostics = auto_align_recordings(
                inventory=recording_inventory, local_paths=recording_local_paths,
                work=active_work, media_base=media_base, days=days, master=fcpxml, roots=roots,
                context=sync_context, prior=prior_alignment, check_cancelled=check_cancelled, log=emit,
            )
            audio_diagnostics = auto_diagnostics + [
                    diagnostic for diagnostic in inventory_diagnostics
                    if diagnostic.get("code") not in {row.get("code") for row in auto_diagnostics}
            ]
        except (OSError, ValueError, KeyError, StopIteration) as error:
            alignment = None
            audio_diagnostics = [{"code": "waveform_alignment_unavailable", "message": "原录音波形自动对齐证据不足或解码失败，已保留旧摆位；不宣称完整录音交付。"}, *inventory_diagnostics]
            emit("录音自动对齐未完成：" + type(error).__name__)
        # A confirmation written while measuring must win; do not silently replace it.
        if report_path.exists():
            latest_alignment = json.loads(report_path.read_text(encoding="utf-8")).get("recording_alignment")
            if latest_alignment != prior_alignment:
                alignment = None
                report["recording_alignment"] = latest_alignment
                audio_diagnostics = [{"code": "recording_authority_changed", "message": "测量期间录音摆位已变化，保留最新确认，自动结果未写入。"}]
        if alignment is not None:
            report["recording_alignment"] = alignment
            from .nle_delivery.sync_audio_delivery import embed_aligned_recordings_in_deliveries, write_recording_audit_csv
            from .timebase import fcpxml_project_timebase

            embedded = embed_aligned_recordings_in_deliveries(
                fcpxml=fcpxml,
                capcut_fcpxml=Path(capcut) if capcut else None,
                premiere_xml=Path(premiere) if premiere else None,
                alignment=alignment,
                local_paths=recording_local_paths,
                inventory=recording_inventory,
                roots=roots,
            )
            report["audio_delivery_embedded"] = embedded
            tb_info = fcpxml_project_timebase(fcpxml)
            fps_val = (
                float(tb_info["numerator"]) / float(tb_info["denominator"])
                if tb_info.get("status") == "confirmed"
                else None
            )
            audit_summary = write_recording_audit_csv(
                fcpxml.parent,
                alignment=alignment,
                inventory=recording_inventory,
                fps=fps_val,
            )
            if audit_summary is not None:
                report["recording_audit_summary"] = audit_summary
            if embedded.get("fcpxml"):
                emit(f"已将 {embedded['placement_count']} 段对齐原 WAV 写入同步交付工程并重新校验")
                _run(script_dir, "validate_fcpxml.py", [str(fcpxml), str(fcpxml.parent)], emit, config_path=active_config, cancel_requested=cancel_requested)
            if embedded.get("capcut_fcpxml") and capcut:
                _run(script_dir, "validate_fcpxml.py", [capcut, str(Path(capcut).parent)], emit, config_path=active_config, cancel_requested=cancel_requested)

        check_cancelled()
        # Atomic publication commit: promote staged work -> work, refresh analysis_fcpxml, commit sync_report.json
        if staging_work is not None:
            _promote_staged_work(staging_work, work)
        if not reuse_video or (alignment is not None and (report.get("audio_delivery_embedded") or {}).get("fcpxml")):
            analysis_path, analysis_reference_mode = _refresh_analysis_reference(
                report_dir / "synchronized.fcpxml",
                fcpxml,
            )
            report["analysis_fcpxml"] = str(analysis_path)
            report["analysis_reference_mode"] = analysis_reference_mode
        report["diagnostics"] = audio_diagnostics
        for diagnostic in audio_diagnostics:
            emit(diagnostic["message"])
        _atomic_json(report_path, report)
        committed = True
        update_progress(total_steps, total_steps)
        return report
    finally:
        _cleanup_staging()


def run_recording_alignment_only(
    config: ProjectConfig,
    log: Callable[[str], None] | None = None,
    progress: Callable[[int, int], None] | None = None,
    cancel_requested: Callable[[], bool] | None = None,
    *,
    workspace_id: str = "",
    project_id: str = "",
    sync_task_id: str = "",
) -> dict[str, Any]:
    """Discover and align independent WAV recordings onto an already-synced video master.

    This avoids re-running the full multi-camera video sync when the user adds a
    separate recording folder (e.g. a sibling WAV directory) after video sync has
    already completed.
    """

    def check_cancelled() -> None:
        if cancel_requested is not None and cancel_requested():
            raise ResourceCancelled("独立录音对齐已按请求取消")

    def emit(text: str) -> None:
        if log:
            log(text)

    def update_progress(done: int, total: int) -> None:
        if progress:
            progress(done, total)

    check_cancelled()
    report_dir = config.output_dir / "sync"
    report_path = report_dir / "sync_report.json"
    if not report_path.is_file():
        raise ValueError("尚未完成多机位视频同步，请先运行多机位同步。")
    report = json.loads(report_path.read_text(encoding="utf-8"))
    if not isinstance(report, dict) or str(report.get("status", "")) != "completed":
        raise ValueError("当前同步母版未就绪，请先完成多机位同步。")

    roots = tuple(config.media_roots or ((config.media_root,) if config.media_root else ()))
    if not roots:
        raise ValueError("当前项目没有已登记的素材或录音目录。")
    missing = [root for root in roots if not root.is_dir()]
    if missing:
        raise FileNotFoundError("素材或录音目录不存在: " + "、".join(str(root) for root in missing))

    work = config.output_dir / ".multicam-sync" / "work"
    media_base_raw = str(report.get("normalized_media_base", "") or "")
    fcpxml_raw = str(report.get("fcpxml", "") or "")
    days = [str(day) for day in (report.get("days") or []) if str(day).strip()]
    effective_sync_task_id = str(sync_task_id or report.get("sync_task_id", "") or "").strip()
    if not work.is_dir() or not media_base_raw or not fcpxml_raw or not days:
        raise ValueError("缺少既有同步缓存（work / master FCPXML），请重新运行完整多机位同步。")
    media_base = Path(media_base_raw)
    fcpxml = Path(fcpxml_raw)
    if not fcpxml.is_file():
        raise FileNotFoundError(f"既有同步母版不存在: {fcpxml}")

    update_progress(0, 3)
    emit(f"正在盘点 {len(roots)} 个目录中的独立 WAV 录音…")
    media_roles, _camera_labels, _media_role_summary = _sync_media_roles(config)
    recording_local_paths: dict = {}
    recording_inventory = discover_recordings(
        roots,
        output=config.output_dir,
        roles=media_roles,
        check_cancelled=check_cancelled,
        local_paths=recording_local_paths,
    )
    inventory_diagnostics = recording_diagnostics(recording_inventory)
    candidate_count = len(recording_inventory.get("candidates") or [])
    update_progress(1, 3)

    report["media_roots"] = [str(root) for root in roots]
    report["recording_inventory"] = recording_inventory
    audio_diagnostics = list(inventory_diagnostics)

    if candidate_count == 0:
        report["diagnostics"] = audio_diagnostics
        _atomic_json(report_path, report)
        update_progress(3, 3)
        emit("已扫描全部已登记目录，未发现可用独立 WAV 录音。")
        return {
            "status": "completed",
            "candidates_found": 0,
            "placed_count": 0,
            "unplaced_count": 0,
        }

    emit(f"已发现 {candidate_count} 条独立 WAV 录音，正在对照已同步视频声波自动对齐…")
    from .recording_auto_alignment import auto_align_recordings

    prior_alignment = report.get("recording_alignment")
    resolved_project_id = str(project_id or getattr(config, "project_id", "") or "").strip()
    sync_context = (workspace_id, resolved_project_id, effective_sync_task_id) if (workspace_id and resolved_project_id and effective_sync_task_id) else None
    try:
        alignment, auto_diagnostics = auto_align_recordings(
            inventory=recording_inventory,
            local_paths=recording_local_paths,
            work=work,
            media_base=media_base,
            days=days,
            master=fcpxml,
            roots=roots,
            context=sync_context,
            prior=prior_alignment,
            check_cancelled=check_cancelled,
            log=emit,
            allow_replace_automatic=True,
        )
        audio_diagnostics = auto_diagnostics + [
            diagnostic
            for diagnostic in inventory_diagnostics
            if diagnostic.get("code") not in {row.get("code") for row in auto_diagnostics}
        ]
    except (OSError, ValueError, KeyError, StopIteration) as error:
        alignment = None
        audio_diagnostics = [
            {
                "code": "waveform_alignment_unavailable",
                "message": "原录音波形自动对齐证据不足或解码失败，已保留旧摆位；不宣称完整录音交付。",
            },
            *inventory_diagnostics,
        ]
        emit("录音自动对齐未完成：" + type(error).__name__)

    update_progress(2, 3)
    placed_count = 0
    aligned_files = 0
    if alignment is not None:
        if effective_sync_task_id:
            report["sync_task_id"] = effective_sync_task_id
        report["recording_alignment"] = alignment
        placed_rows = alignment.get("placements") or []
        placed_count = len(placed_rows)
        aligned_files = len({str(p.get("media_id", "")) for p in placed_rows if isinstance(p, dict) and p.get("media_id")})
        from .nle_delivery.sync_audio_delivery import embed_aligned_recordings_in_deliveries, write_recording_audit_csv
        from .timebase import fcpxml_project_timebase

        tb_info = fcpxml_project_timebase(fcpxml)
        fps_val = (
            float(tb_info["numerator"]) / float(tb_info["denominator"])
            if tb_info.get("status") == "confirmed"
            else None
        )
        immutable_delivery = (fcpxml.parent / "delivery_receipt.json").is_file()
        if immutable_delivery:
            audit_summary = write_recording_audit_csv(
                report_dir,
                alignment=alignment,
                inventory=recording_inventory,
                fps=fps_val,
            )
            if audit_summary is not None:
                report["recording_audit_summary"] = audit_summary
            emit("已完成新版独立录音对轨（原有已交付版本目录保持不变，可在「导出工程」一键生成新版交付文件）")
        else:
            capcut = str(report.get("capcut_fcpxml", "") or "")
            premiere = str(report.get("premiere_xml", "") or "")
            embedded = embed_aligned_recordings_in_deliveries(
                fcpxml=fcpxml,
                capcut_fcpxml=Path(capcut) if capcut else None,
                premiere_xml=Path(premiere) if premiere else None,
                alignment=alignment,
                local_paths=recording_local_paths,
                inventory=recording_inventory,
                roots=roots,
            )
            report["audio_delivery_embedded"] = embedded
            audit_summary = write_recording_audit_csv(
                fcpxml.parent,
                alignment=alignment,
                inventory=recording_inventory,
                fps=fps_val,
            )
            if audit_summary is not None:
                report["recording_audit_summary"] = audit_summary
            if embedded.get("fcpxml"):
                emit(f"已将 {embedded['placement_count']} 段对齐原 WAV 写入同步交付工程")
                analysis_path, analysis_reference_mode = _refresh_analysis_reference(
                    report_dir / "synchronized.fcpxml",
                    fcpxml,
                )
                report["analysis_fcpxml"] = str(analysis_path)
                report["analysis_reference_mode"] = analysis_reference_mode

    report["diagnostics"] = audio_diagnostics
    for diagnostic in audio_diagnostics:
        emit(diagnostic["message"])
    check_cancelled()
    _atomic_json(report_path, report)
    update_progress(3, 3)
    emit(f"独立录音对齐完成：发现 {candidate_count} 条，自动对齐 {aligned_files} 条（共 {placed_count} 段上轨）。")
    return {
        "status": "completed",
        "candidates_found": candidate_count,
        "aligned_files": aligned_files,
        "placed_count": placed_count,
        "unplaced_count": max(0, candidate_count - aligned_files),
    }
