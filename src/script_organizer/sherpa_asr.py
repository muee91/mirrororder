"""Cross-platform offline Chinese/multilingual ASR via sherpa-onnx SenseVoice.

Discovery (`sherpa_asr_available()`) is strictly stat-only and never imports
native libraries or triggers network downloads.
"""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from pathlib import Path
from typing import Any, Callable

import numpy as np

from .device_runtime_settings import application_support_root
from .resource_scheduler import ResourceCancelled

SENSE_VOICE_ZH_ARCHIVE = {
    "name": "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17",
    "license": "Apache-2.0",
    "url": "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17.tar.bz2",
    "files": ("model.int8.onnx", "tokens.txt"),
}

_CONTROL_TAG_RE = re.compile(r"<\|[^|>]+\|>")
_RECOGNIZER_CACHE: dict[tuple[str, str, int], Any] = {}


def _activate_runtime_packages_stat_only() -> None:
    pkg_dir = application_support_root() / "runtime" / "python-packages"
    if pkg_dir.is_dir():
        text = str(pkg_dir)
        if text not in sys.path:
            sys.path.insert(0, text)


def sherpa_asr_model_dir() -> Path:
    return application_support_root() / "models" / "asr" / "sense-voice-zh"


def sherpa_asr_available() -> dict[str, Any]:
    """Stat-only availability check. Never imports sherpa_onnx or downloads."""
    _activate_runtime_packages_stat_only()
    has_sherpa = importlib.util.find_spec("sherpa_onnx") is not None
    has_ffmpeg = bool(shutil.which("ffmpeg"))
    model_dir = sherpa_asr_model_dir()
    model_ok = all(
        (model_dir / name).is_file() and (model_dir / name).stat().st_size > 0
        for name in SENSE_VOICE_ZH_ARCHIVE["files"]
    )
    return {
        "ready": bool(has_sherpa and has_ffmpeg and model_ok),
        "sherpa_onnx": has_sherpa,
        "ffmpeg": has_ffmpeg,
        "model_ready": model_ok,
        "model_dir": str(model_dir),
        "model": SENSE_VOICE_ZH_ARCHIVE["name"],
    }


def ensure_sherpa_asr_model(
    progress: Callable[[int, int], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> Path:
    target = sherpa_asr_model_dir()
    if all((target / name).is_file() and (target / name).stat().st_size > 0 for name in SENSE_VOICE_ZH_ARCHIVE["files"]):
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mirrororder-sensevoice-") as tmp:
        tmp_path = Path(tmp)
        archive_path = tmp_path / "sensevoice.tar.bz2"
        req = urllib.request.Request(SENSE_VOICE_ZH_ARCHIVE["url"], headers={"User-Agent": "MirrorOrder/1.0"})
        with urllib.request.urlopen(req, timeout=120) as resp, archive_path.open("wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            while True:
                if cancelled and cancelled():
                    raise ResourceCancelled("SenseVoice 模型下载已取消")
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        extract_dir = tmp_path / "extracted"
        extract_dir.mkdir()
        with tarfile.open(archive_path, "r:bz2") as tf:
            base_resolved = extract_dir.resolve()
            for member in tf.getmembers():
                dest = (extract_dir / member.name).resolve()
                if not dest.is_relative_to(base_resolved):
                    raise RuntimeError("模型压缩包包含非法路径")
            tf.extractall(extract_dir)
        found: dict[str, Path] = {}
        for name in SENSE_VOICE_ZH_ARCHIVE["files"]:
            matches = list(extract_dir.rglob(name))
            if not matches:
                raise RuntimeError(f"模型压缩包缺少 {name}")
            found[name] = matches[0]
        staging = target.with_name(target.name + ".tmp")
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        for name, src in found.items():
            shutil.copy2(src, staging / name)
        if target.exists():
            shutil.rmtree(target)
        staging.rename(target)
    return target


def _clean_sensevoice_text(raw: str) -> str:
    cleaned = _CONTROL_TAG_RE.sub("", str(raw or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def _segment_speech_chunks(
    samples: np.ndarray,
    sr: int = 16000,
    *,
    max_chunk_seconds: float = 24.0,
    min_speech_seconds: float = 0.25,
    silence_gap_seconds: float = 0.45,
) -> list[tuple[float, float]]:
    if samples.size < int(sr * min_speech_seconds):
        return []
    frame_len = int(sr * 0.020)
    hop_len = int(sr * 0.010)
    if samples.size < frame_len:
        return []
    n_frames = 1 + (samples.size - frame_len) // hop_len
    frames = np.lib.stride_tricks.sliding_window_view(samples, frame_len)[::hop_len][:n_frames]
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1) + 1e-12)
    noise_floor = float(np.percentile(rms, 15))
    thresh = max(0.004, min(0.03, noise_floor * 2.5))
    active = rms >= thresh
    if not np.any(active):
        return []

    min_gap_frames = max(1, int(round(silence_gap_seconds / 0.010)))
    min_speech_frames = max(1, int(round(min_speech_seconds / 0.010)))

    # Collect raw active runs
    runs: list[tuple[int, int]] = []
    in_run = False
    start_f = 0
    for i, flag in enumerate(active):
        if flag and not in_run:
            in_run = True
            start_f = i
        elif not flag and in_run:
            in_run = False
            runs.append((start_f, i))
    if in_run:
        runs.append((start_f, n_frames))

    # Merge runs separated by short silence gaps
    merged: list[tuple[int, int]] = []
    for s_f, e_f in runs:
        if merged and s_f - merged[-1][1] <= min_gap_frames:
            merged[-1] = (merged[-1][0], e_f)
        else:
            merged.append((s_f, e_f))

    total_sec = float(samples.size) / sr
    pad_sec = 0.20
    max_frames = max(1, int(round(max_chunk_seconds / 0.010)))
    chunks: list[tuple[float, float]] = []
    for s_f, e_f in merged:
        if e_f - s_f < min_speech_frames:
            continue
        cur = s_f
        while cur < e_f:
            if e_f - cur <= max_frames:
                s_sec = max(0.0, cur * 0.010 - pad_sec)
                e_sec = min(total_sec, e_f * 0.010 + pad_sec)
                chunks.append((round(s_sec, 3), round(e_sec, 3)))
                break
            search_lo = cur + max(1, int(max_frames * 0.6))
            search_hi = min(e_f, cur + max_frames)
            split_f = search_lo + int(np.argmin(rms[search_lo:search_hi]))
            s_sec = max(0.0, cur * 0.010 - pad_sec)
            e_sec = min(total_sec, split_f * 0.010 + 0.05)
            chunks.append((round(s_sec, 3), round(e_sec, 3)))
            cur = split_f
    return chunks


def _decode_audio_16k(media_path: Path, cancelled: Callable[[], bool] | None = None) -> np.ndarray:
    if cancelled and cancelled():
        raise ResourceCancelled("转写已取消")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("未找到 ffmpeg，无法解码音频")
    completed = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(media_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "f32le",
            "pipe:1",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=180,
        check=True,
    )
    if not completed.stdout:
        return np.array([], dtype=np.float32)
    return np.frombuffer(completed.stdout, dtype="<f4").astype(np.float32, copy=False)


def _get_recognizer(model_dir: Path, language: str, num_threads: int) -> Any:
    _activate_runtime_packages_stat_only()
    import sherpa_onnx  # type: ignore

    key = (str(model_dir), language or "auto", int(num_threads))
    cached = _RECOGNIZER_CACHE.get(key)
    if cached is not None:
        return cached
    recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model_dir / "model.int8.onnx"),
        tokens=str(model_dir / "tokens.txt"),
        language=language or "auto",
        use_itn=True,
        num_threads=max(1, int(num_threads)),
        provider="cpu",
    )
    _RECOGNIZER_CACHE[key] = recognizer
    return recognizer


def transcribe_sherpa_sensevoice(
    media_path: str | Path,
    *,
    language: str = "zh",
    model_dir: Path | None = None,
    num_threads: int = 2,
    cancelled: Callable[[], bool] | None = None,
) -> list[dict[str, Any]]:
    path = Path(media_path)
    if not path.is_file():
        raise FileNotFoundError(f"媒体文件不存在: {path}")
    resolved_dir = model_dir or sherpa_asr_model_dir()
    samples = _decode_audio_16k(path, cancelled=cancelled)
    chunks = _segment_speech_chunks(samples, sr=16000)
    if not chunks:
        return []
    recognizer = _get_recognizer(resolved_dir, language, num_threads)
    results: list[dict[str, Any]] = []
    for s_sec, e_sec in chunks:
        if cancelled and cancelled():
            raise ResourceCancelled("转写已取消")
        lo = max(0, int(round(s_sec * 16000)))
        hi = min(samples.size, int(round(e_sec * 16000)))
        if hi <= lo:
            continue
        stream = recognizer.create_stream()
        stream.accept_waveform(16000, np.ascontiguousarray(samples[lo:hi]))
        recognizer.decode_stream(stream)
        text = _clean_sensevoice_text(getattr(stream.result, "text", ""))
        if text:
            results.append({"start": round(s_sec, 3), "end": round(e_sec, 3), "text": text})
    return results


__all__ = [
    "SENSE_VOICE_ZH_ARCHIVE",
    "_clean_sensevoice_text",
    "_segment_speech_chunks",
    "ensure_sherpa_asr_model",
    "sherpa_asr_available",
    "sherpa_asr_model_dir",
    "transcribe_sherpa_sensevoice",
]
