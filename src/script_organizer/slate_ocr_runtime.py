"""项目级场记识别：读取项目自带场记，逐页提取候选并持久化。

这是 evidence/proposal 的 durable 实现：后台任务负责分批调用视觉模型，
把每一页的候选写到项目本地状态文件；任何写入场记 authority 的动作仍由
人工在 UI 核对后完成。响应/状态文件永远不包含绝对路径或 API Key。
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .media_identity import _atomic_json
from .paper_vlm_intake import (
    MAX_IMAGE_BYTES,
    MAX_PDF_BYTES,
    MAX_PDF_PAGES,
    _as_camera_clips,
    extract_paper_slate_photo_candidates,
    pdf_page_count,
    validate_image_payload,
)
from .vision_provider import VisionProviderConfig

CANDIDATES_CONTRACT = "slate_candidates.v1"
SLATE_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}
SLATE_SUFFIXES = {".pdf", *SLATE_IMAGE_SUFFIXES}
MAX_SLATE_PHOTOS = 60
_STATUS_VALUES = {"usable", "partial", "ng", "unmarked"}
_CANDIDATE_FIELDS = (
    "page", "row", "episode", "scene", "shot", "take", "status",
    "note", "confidence", "authority",
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def candidates_path(config: Any) -> Path:
    return Path(config.output_dir) / "slate_candidates.json"


def _natural_sort_key(name: str) -> list[Any]:
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", name)]


def _list_slate_dir_photos(directory: Path) -> list[Path]:
    photos: list[Path] = []
    try:
        entries = list(directory.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_file():
            continue
        if entry.name.startswith(".") or entry.name.startswith("._"):
            continue
        if entry.suffix.lower() in SLATE_IMAGE_SUFFIXES:
            photos.append(entry)
    photos.sort(key=lambda item: _natural_sort_key(item.name))
    return photos[:MAX_SLATE_PHOTOS]


def _slate_display_name(slate: Path | None) -> str:
    if slate is None:
        return ""
    if slate.is_dir():
        count = len(_list_slate_dir_photos(slate))
        return f"场记照片集（{count} 页）" if count else slate.name[:200]
    return slate.name[:200]


def empty_candidates(project_id: str, config: Any | None = None) -> dict[str, Any]:
    slate = _slate_source(config) if config is not None else None
    return {
        "contract": CANDIDATES_CONTRACT,
        "project_id": project_id,
        "slate_attached": slate is not None,
        "slate_name": _slate_display_name(slate),
        "status": "none",
        "revision": 0,
        "pages_total": 0,
        "pages_done": 0,
        "candidates": [],
        "warning": "",
        "error": "",
        "provider": "",
        "model": "",
        "started_at": "",
        "completed_at": "",
        "updated_at": "",
        "task_id": "",
    }


def _safe_candidates(rows: object) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for value in rows if isinstance(rows, list) else []:
        if not isinstance(value, dict):
            continue
        row = {field: value.get(field) for field in _CANDIDATE_FIELDS}
        row["page"] = str(row.get("page") or "1")[:60]
        try:
            row["row"] = max(0, int(row.get("row") or 0))
        except (TypeError, ValueError):
            row["row"] = 0
        episode = row.get("episode")
        row["episode"] = int(episode) if isinstance(episode, int) and not isinstance(episode, bool) and episode > 0 else None
        for key in ("scene", "shot", "take", "note"):
            row[key] = str(row.get(key) or "")[:600]
        row["status"] = str(row.get("status") or "unmarked")
        if row["status"] not in _STATUS_VALUES:
            row["status"] = "unmarked"
        try:
            confidence = float(row.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        row["confidence"] = round(min(1.0, max(0.0, confidence)), 3)
        row["authority"] = False
        camera_clips = _as_camera_clips(value.get("camera_clips"))
        if camera_clips:
            row["camera_clips"] = camera_clips
        result.append(row)
    return result


def _write(config: Any, state: dict[str, Any]) -> None:
    state = {**state, "updated_at": _now()}
    _atomic_json(candidates_path(config), state)


def read_slate_candidates(config: Any, project_id: str) -> dict[str, Any]:
    """Lightweight GET read model. Never performs OCR or model work."""
    base = empty_candidates(project_id, config)
    try:
        raw = json.loads(candidates_path(config).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return base
    if not isinstance(raw, dict) or raw.get("contract") != CANDIDATES_CONTRACT:
        return base
    if raw.get("project_id") != project_id:
        return base
    for key in base:
        if key == "candidates":
            base[key] = _safe_candidates(raw.get("candidates"))
        elif key in {"project_id", "slate_attached", "slate_name"}:
            # The project config is the authority for which slate is attached.
            continue
        elif key in {"revision", "pages_total", "pages_done"}:
            try:
                base[key] = max(0, int(raw.get(key) or 0))
            except (TypeError, ValueError):
                base[key] = 0
        elif isinstance(base[key], bool):
            base[key] = bool(raw.get(key))
        elif isinstance(base[key], str):
            base[key] = str(raw.get(key) or "")[:1200]
    return base


def _slate_source(config: Any) -> Path | None:
    slate = getattr(config, "slate", None)
    if not slate:
        return None
    try:
        path = Path(slate).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if path.is_file():
        return path
    if path.is_dir() and _list_slate_dir_photos(path):
        return path
    return None


def _normalize_slate_photo_bytes(raw: bytes, *, max_edge: int = 2200, quality: int = 86) -> bytes:
    """Keep slate photos crisp for handwritten OCR while staying well below MAX_IMAGE_BYTES."""
    if not raw:
        raise ValueError("场记图片为空")
    try:
        import cv2  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]

        arr = np.frombuffer(raw, dtype=np.uint8)
        image = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if image is not None and image.size > 0:
            height, width = image.shape[:2]
            longest = max(height, width)
            if longest > max_edge or len(raw) > 2_500_000:
                if longest > max_edge:
                    scale = float(max_edge) / float(longest)
                    image = cv2.resize(
                        image,
                        (max(1, int(round(width * scale))), max(1, int(round(height * scale)))),
                        interpolation=cv2.INTER_AREA,
                    )
                ok, encoded = cv2.imencode(".jpg", image, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
                if ok and len(encoded) <= MAX_IMAGE_BYTES:
                    return bytes(encoded.tobytes())
    except Exception:
        pass
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("单张场记照片超过 8MB 大小上限")
    return raw


def _update_project_toml_slate(config_path: Path, relative_slate: str) -> None:
    """Persist relative [input].slate inside project.toml without writing any device absolute path."""
    text = config_path.read_text(encoding="utf-8")
    quoted = json.dumps(relative_slate, ensure_ascii=False)
    lines = text.splitlines()
    out: list[str] = []
    in_input = False
    replaced = False
    inserted_in_input = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_input and not replaced:
                out.append(f"slate = {quoted}")
                replaced = True
                inserted_in_input = True
            in_input = stripped == "[input]"
            out.append(line)
            continue
        if in_input and re.match(r"^slate\s*=", stripped):
            out.append(f"slate = {quoted}")
            replaced = True
            continue
        out.append(line)
    if in_input and not replaced:
        out.append(f"slate = {quoted}")
        replaced = True
        inserted_in_input = True
    if not replaced:
        if out and out[-1].strip():
            out.append("")
        out.append("[input]")
        out.append(f"slate = {quoted}")
    _ = inserted_in_input
    tmp = config_path.with_suffix(".toml.tmp")
    tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
    tmp.replace(config_path)


def attach_project_slate_source(
    config: Any,
    *,
    project_id: str,
    source_dir: str = "",
    images: list[dict[str, Any] | str] | None = None,
    pdf_base64: str = "",
    filename: str = "",
) -> dict[str, Any]:
    """Attach a PDF or multi-photo batch to a project under inputs/ and register it in project.toml."""
    config_path = Path(config.config_path).expanduser().resolve()
    project_root = config_path.parent
    inputs_dir = project_root / "inputs"
    inputs_dir.mkdir(parents=True, exist_ok=True)

    photo_payloads: list[tuple[str, bytes]] = []
    if source_dir and str(source_dir).strip():
        folder = Path(str(source_dir).strip()).expanduser().resolve()
        if not folder.is_dir():
            raise ValueError("场记照片文件夹不存在")
        found = _list_slate_dir_photos(folder)
        if not found:
            raise ValueError("所选文件夹中没有可识别的 JPG / PNG / WEBP 场记照片")
        for photo in found:
            photo_payloads.append((photo.name, _normalize_slate_photo_bytes(photo.read_bytes())))
    elif images:
        if not isinstance(images, list) or not images:
            raise ValueError("请至少选择 1 张场记照片")
        if len(images) > MAX_SLATE_PHOTOS:
            raise ValueError(f"单次最多附带 {MAX_SLATE_PHOTOS} 张场记照片")
        items: list[tuple[str, str]] = []
        for idx, item in enumerate(images, start=1):
            if isinstance(item, dict):
                name = str(item.get("name") or f"page-{idx:03d}.jpg")
                b64 = str(item.get("data_url") or item.get("image_base64") or "")
            else:
                name = f"page-{idx:03d}.jpg"
                b64 = str(item or "")
            if Path(name).name.startswith(".") or Path(name).name.startswith("._"):
                continue
            items.append((name, b64))
        if not items:
            raise ValueError("所选文件中没有有效的场记照片")
        items.sort(key=lambda pair: _natural_sort_key(pair[0]))
        for name, b64 in items:
            raw_bytes, _mime = validate_image_payload(b64)
            photo_payloads.append((name, _normalize_slate_photo_bytes(raw_bytes)))
    elif pdf_base64 and str(pdf_base64).strip():
        raw_str = str(pdf_base64).strip()
        if raw_str.startswith("data:"):
            _hdr, sep, enc = raw_str.partition(",")
            if not sep:
                raise ValueError("PDF data URI 格式无效")
            raw_str = enc
        raw_str = "".join(raw_str.split())
        raw_str += "=" * (-len(raw_str) % 4)
        try:
            pdf_bytes = base64.b64decode(raw_str, validate=True)
        except (ValueError, binascii.Error) as error:
            raise ValueError("PDF 解码失败") from error
        if not pdf_bytes.startswith(b"%PDF-"):
            raise ValueError("文件不是有效的 PDF")
        if len(pdf_bytes) > MAX_PDF_BYTES:
            raise ValueError("PDF 超过 20MB 大小上限")
        pages = max(1, min(pdf_page_count(pdf_bytes), MAX_PDF_PAGES))
        target_pdf = inputs_dir / "paper-slate.pdf"
        tmp_pdf = target_pdf.with_suffix(".pdf.tmp")
        tmp_pdf.write_bytes(pdf_bytes)
        tmp_pdf.replace(target_pdf)
        _update_project_toml_slate(config_path, "./inputs/paper-slate.pdf")
        previous = read_slate_candidates(config, project_id)
        state = empty_candidates(project_id)
        state.update({
            "slate_attached": True,
            "slate_name": (Path(filename).name[:200] if filename else "paper-slate.pdf"),
            "pages_total": pages,
            "revision": previous["revision"] + 1,
        })
        _write(config, state)
        return {
            "contract": "slate_source.v1",
            "project_id": project_id,
            "kind": "pdf",
            "slate_attached": True,
            "slate_name": state["slate_name"],
            "pages_total": pages,
        }
    else:
        raise ValueError("请提供场记照片文件夹、照片列表或 PDF 文件")

    # Write photo batch atomically into inputs/slate-photos/
    target_dir = inputs_dir / "slate-photos"
    staging_dir = Path(tempfile.mkdtemp(prefix="slate-photos-", dir=str(inputs_dir)))
    try:
        for idx, (_orig_name, img_bytes) in enumerate(photo_payloads, start=1):
            (staging_dir / f"page-{idx:03d}.jpg").write_bytes(img_bytes)
        if target_dir.exists():
            shutil.rmtree(target_dir)
        staging_dir.replace(target_dir)
    except Exception:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise

    _update_project_toml_slate(config_path, "./inputs/slate-photos")
    previous = read_slate_candidates(config, project_id)
    state = empty_candidates(project_id)
    pages_total = len(photo_payloads)
    state.update({
        "slate_attached": True,
        "slate_name": f"场记照片集（{pages_total} 页）",
        "pages_total": pages_total,
        "revision": previous["revision"] + 1,
    })
    _write(config, state)
    return {
        "contract": "slate_source.v1",
        "project_id": project_id,
        "kind": "photo_batch",
        "slate_attached": True,
        "slate_name": state["slate_name"],
        "pages_total": pages_total,
    }


def _summary(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": state["status"],
        "pages_total": state["pages_total"],
        "pages_done": state["pages_done"],
        "candidate_count": len(state["candidates"]),
        "revision": state["revision"],
        "warning": state["warning"],
        "error": state["error"],
    }


def run_slate_ocr(
    config: Any,
    *,
    project_id: str,
    task_id: str = "",
    progress: Callable[[int, int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
    vision_config: VisionProviderConfig | None = None,
) -> dict[str, Any]:
    """Recognize the project's attached slate as a cancellable durable task.

    Returns a small summary for the task result; the full candidate list is
    persisted separately and read through ``read_slate_candidates``.
    """
    slate = _slate_source(config)
    previous = read_slate_candidates(config, project_id)
    state = empty_candidates(project_id)
    state.update({
        "status": "running",
        "revision": previous["revision"] + 1,
        "slate_attached": slate is not None,
        "slate_name": _slate_display_name(slate),
        "started_at": _now(),
        "task_id": str(task_id or "")[:96],
    })
    _write(config, state)

    if slate is None:
        state["status"] = "failed"
        state["error"] = "项目未附带可读取的场记文件；请在场记页导入 PDF 或照片文件夹。"
        state["completed_at"] = _now()
        _write(config, state)
        return _summary(state)

    if slate.is_dir():
        photos = _list_slate_dir_photos(slate)
        if not photos:
            state["status"] = "failed"
            state["error"] = "场记照片目录中没有可读取的图片。"
            state["completed_at"] = _now()
            _write(config, state)
            return _summary(state)
        total = len(photos)
        state["pages_total"] = total
        _write(config, state)

        candidates: list[dict[str, Any]] = []
        warnings: list[str] = []
        for page, photo_path in enumerate(photos, start=1):
            if cancelled and cancelled():
                state["status"] = "cancelled"
                state["warning"] = "；".join(warnings[-20:])[:1200]
                state["completed_at"] = _now()
                _write(config, state)
                return _summary(state)
            payload: dict[str, Any] = {
                "file_path": str(photo_path),
                "page_label": str(page),
            }
            result: dict[str, Any] = {"candidates": [], "warning": ""}
            try:
                result = extract_paper_slate_photo_candidates(payload, config=vision_config)
            except ValueError as error:
                warnings.append(f"第 {page} 页识别失败：{str(error)[:200]}")
            except Exception:
                warnings.append(f"第 {page} 页识别失败：视觉模型暂不可用")
            candidates.extend(_safe_candidates(result.get("candidates")))
            page_warning = str(result.get("warning") or "").strip()
            if page_warning:
                warnings.append(f"第 {page} 页：{page_warning[:200]}")
            state["pages_done"] = page
            state["candidates"] = candidates
            state["warning"] = "；".join(warnings[-20:])[:1200]
            state["provider"] = str(result.get("provider") or "")[:80]
            state["model"] = str(result.get("model") or "")[:200]
            _write(config, state)
            if progress:
                progress(page, total)

        if not candidates and warnings:
            state["status"] = "failed"
            state["error"] = warnings[-1][:300]
        else:
            state["status"] = "completed"
            state["error"] = ""
        state["completed_at"] = _now()
        _write(config, state)
        return _summary(state)

    if slate.suffix.lower() not in SLATE_SUFFIXES:
        state["status"] = "failed"
        state["error"] = "场记文件必须是 PDF、JPEG、PNG 或 WEBP。"
        state["completed_at"] = _now()
        _write(config, state)
        return _summary(state)

    try:
        if slate.stat().st_size > MAX_PDF_BYTES:
            raise ValueError("场记文件超过 20MB 大小上限")
        source_bytes = slate.read_bytes()
    except (OSError, ValueError) as error:
        state["status"] = "failed"
        state["error"] = str(error)
        state["completed_at"] = _now()
        _write(config, state)
        return _summary(state)

    is_pdf = slate.suffix.lower() == ".pdf" or source_bytes.startswith(b"%PDF-")
    total = max(1, min(pdf_page_count(source_bytes) if is_pdf else 1, MAX_PDF_PAGES))
    state["pages_total"] = total
    _write(config, state)

    candidates: list[dict[str, Any]] = []
    warnings: list[str] = []
    for page in range(1, total + 1):
        if cancelled and cancelled():
            state["status"] = "cancelled"
            state["warning"] = "；".join(warnings[-20:])[:1200]
            state["completed_at"] = _now()
            _write(config, state)
            return _summary(state)
        payload: dict[str, Any] = {
            "file_path": str(slate),
            "page_label": str(page),
        }
        if is_pdf and total > 1:
            payload["pdf_page_start"] = page
            payload["pdf_page_limit"] = 1
        result: dict[str, Any] = {"candidates": [], "warning": ""}
        try:
            result = extract_paper_slate_photo_candidates(payload, config=vision_config)
        except ValueError as error:
            warnings.append(f"第 {page} 页识别失败：{str(error)[:200]}")
        except Exception:
            warnings.append(f"第 {page} 页识别失败：视觉模型暂不可用")
        candidates.extend(_safe_candidates(result.get("candidates")))
        page_warning = str(result.get("warning") or "").strip()
        if page_warning:
            warnings.append(f"第 {page} 页：{page_warning[:200]}")
        state["pages_done"] = page
        state["candidates"] = candidates
        state["warning"] = "；".join(warnings[-20:])[:1200]
        state["provider"] = str(result.get("provider") or "")[:80]
        state["model"] = str(result.get("model") or "")[:200]
        _write(config, state)
        if progress:
            progress(page, total)

    if not candidates and warnings:
        state["status"] = "failed"
        state["error"] = warnings[-1][:300]
    else:
        state["status"] = "completed"
        state["error"] = ""
    state["completed_at"] = _now()
    _write(config, state)
    return _summary(state)


__all__ = [
    "CANDIDATES_CONTRACT",
    "SLATE_IMAGE_SUFFIXES",
    "SLATE_SUFFIXES",
    "attach_project_slate_source",
    "candidates_path",
    "empty_candidates",
    "read_slate_candidates",
    "run_slate_ocr",
]
