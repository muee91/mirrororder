"""Bounded local-window waveform suggestion (Force-Match proposal) near playhead.

Strict evidence/proposal boundary:
- Never writes to sync_report.json or recording_alignment.
- Returns a proposal contract with authority=False for human audition & confirmation.
"""
from __future__ import annotations

import csv
import json
import re
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any, Iterable

import numpy as np
from scipy.fft import irfft, next_fast_len, rfft, rfftfreq
from scipy.signal import correlate

from .media_identity import DeviceMediaStore
from .recording_waveform_solver import _emphasize
from .sync_timeline_runtime import build_sync_timeline

SR = 16000
CONTRACT = "sync_recording_suggestion.v1"


def _parse_channel(value: object) -> str | int:
    if value is None or value == "" or str(value).strip().lower() == "mix":
        return "mix"
    if isinstance(value, bool):
        raise ValueError("channel 参数无效")
    try:
        ch = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError("channel 参数无效") from error
    if not 0 <= ch < 32:
        raise ValueError("channel 超出范围 (0..31)")
    return ch


def _decode_wav_head(path: Path, seconds: float, channel: str | int) -> np.ndarray:
    audio_filter = ["-af", f"pan=mono|c0=c{channel}"] if isinstance(channel, int) else ["-ac", "1"]
    command = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-i",
        str(path),
        "-t",
        f"{max(1.0, min(12.0, seconds)):.3f}",
        *audio_filter,
        "-ar",
        str(SR),
        "-f",
        "f32le",
        "pipe:1",
    ]
    completed = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=8, check=False)
    if completed.returncode != 0 or not completed.stdout:
        return np.array([], dtype="<f4")
    arr = np.frombuffer(completed.stdout, dtype="<f4")
    peak = float(np.max(np.abs(arr), initial=0.0))
    return (arr / max(1.0, peak)).astype(np.float32, copy=False)


def _match_local_gcc_phat(search: np.ndarray, pattern: np.ndarray) -> tuple[int, float, float] | None:
    if search.size <= pattern.size + 4 or pattern.size < SR // 2:
        return None
    s = _emphasize(search)
    p = _emphasize(pattern)
    p = p - p.mean()
    if float(np.linalg.norm(p)) < 1e-5 * np.sqrt(p.size):
        return None
    n = next_fast_len(s.size + p.size - 1)
    S = rfft(s, n=n)
    P = rfft(p, n=n)
    G = S * np.conj(P)
    freqs = rfftfreq(n, d=1.0 / SR)
    band = (freqs >= 250.0) & (freqs <= 3400.0)
    if not np.any(band):
        band = freqs > 0.0
    mag = np.abs(G)
    reg = float(np.median(mag[band])) * 1e-3 + 1e-12
    W = np.zeros_like(G)
    W[band] = G[band] / (np.power(mag[band], 0.85) + reg)
    cc = irfft(W, n=n)
    valid_len = s.size - p.size + 1
    scores = np.abs(cc[:valid_len])
    if scores.size == 0:
        return None
    win = int(np.argmax(scores))
    peak = float(scores[win])
    med = float(np.median(scores)) + 1e-12
    psr = peak / med
    if psr < 10.0:
        return None
    neighborhood = max(1, SR // 100)
    alt_peak = max(
        float(np.max(scores[: max(0, win - neighborhood)], initial=0.0)),
        float(np.max(scores[win + neighborhood + 1 :], initial=0.0)),
    )
    if alt_peak / max(peak, 1e-12) > 0.72:
        return None
    best = min(0.85, 0.45 + 0.025 * (psr - 8.0))
    alt = round(best * (alt_peak / max(peak, 1e-12)), 4)
    return win, round(best, 4), alt


def _match_local(search: np.ndarray, pattern: np.ndarray) -> tuple[int, float, float] | None:
    if search.size <= pattern.size + 4 or pattern.size < SR // 2:
        return None
    s = _emphasize(search)
    p = _emphasize(pattern)
    p = p - p.mean()
    mag = float(np.linalg.norm(p))
    if mag < 1e-5 * np.sqrt(p.size):
        return None
    width = p.size
    sums = np.r_[0.0, np.cumsum(s)]
    squares = np.r_[0.0, np.cumsum(s ** 2)]
    means = sums[width:] - sums[:-width]
    energy = np.maximum(0.0, squares[width:] - squares[:-width] - means ** 2 / width)
    numerator = correlate(s, p, mode="valid", method="fft")
    denom = mag * np.sqrt(energy)
    scores = np.zeros_like(numerator)
    np.divide(np.abs(numerator), denom, out=scores, where=denom > mag * 1e-5 * np.sqrt(p.size))
    win = int(np.argmax(scores))
    best = min(1.0, float(scores[win]))
    neighborhood = max(1, SR // 100)
    alt = max(
        float(np.max(scores[: max(0, win - neighborhood)], initial=0.0)),
        float(np.max(scores[win + neighborhood + 1 :], initial=0.0)),
    )
    if best < 0.48:
        gcc = _match_local_gcc_phat(search, pattern)
        if gcc is not None and gcc[1] > best:
            return gcc
    return win, best, alt


def suggest_recording_near_playhead(
    project: Any,
    tasks: Iterable[object],
    body: object = None,
) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise ValueError("局部吸附参数必须是对象")
    timeline = build_sync_timeline(project, tasks)
    if not timeline.get("ready"):
        raise ValueError("同步母版尚未就绪，无法进行局部吸附")
    timebase = timeline.get("timebase") or {}
    if timebase.get("status") != "confirmed":
        raise ValueError("同步母版时间基尚未确认")
    numerator = int(timebase.get("numerator", 0) or 0)
    denominator = int(timebase.get("denominator", 0) or 0)
    if numerator <= 0 or denominator <= 0:
        raise ValueError("同步母版时间基无效")

    media_id = str(body.get("media_id") or "").strip()
    if not re.fullmatch(r"M_[0-9a-f]{24}", media_id):
        raise ValueError("录音 media_id 无效")
    center_frame = body.get("center_frame")
    if type(center_frame) is not int or center_frame < 0:
        raise ValueError("center_frame 必须是非负整数")
    window_seconds = body.get("window_seconds", 15)
    if isinstance(window_seconds, bool) or not isinstance(window_seconds, (int, float)):
        raise ValueError("window_seconds 参数无效")
    window_seconds = max(5.0, min(30.0, float(window_seconds)))
    channel = _parse_channel(body.get("channel", "mix"))

    output_dir = Path(project.config.output_dir)
    report_path = output_dir / "sync" / "sync_report.json"
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        report = {}
    candidates = {
        str(row.get("media_id", "")): row
        for row in ((report.get("recording_inventory") or {}).get("candidates") or [])
        if isinstance(row, dict) and row.get("media_id")
    }
    candidate = candidates.get(media_id)
    if not candidate or candidate.get("status") != "unverified_candidate":
        raise ValueError("该 WAV 不是当前同步版本的可确认候选")
    role = candidate.get("audio_role_hint") if isinstance(candidate.get("audio_role_hint"), dict) else {}
    if role.get("sync_eligible") is False:
        raise ValueError("该音频已标记为音乐或音效，不能吸附到同期声轨")

    sample_rate = int(candidate.get("sample_rate") or 0)
    sample_count = int(candidate.get("sample_count") or 0)
    if sample_rate <= 0 or sample_count <= 0:
        raise ValueError("当前 WAV 缺少可用时长信息")
    rec_frames = int(round(float(Fraction(sample_count, sample_rate) * Fraction(numerator, denominator))))
    master_frames = int(round(max(0.0, float(timeline.get("duration_seconds") or 0.0)) * numerator / denominator))
    if rec_frames <= 0 or master_frames <= 0:
        raise ValueError("母版或录音有效帧数为零")

    workspace_id = str(getattr(project, "workspace_id", "") or "")
    project_id = str(getattr(project, "project_id", "") or "")
    resolved = ""
    if workspace_id:
        resolved = DeviceMediaStore().resolve(workspace_id, project_id, {"media_id": media_id, "name": candidate.get("name", "")})
    if not resolved or not Path(resolved).is_file():
        raise ValueError("该同期录音尚未在本机素材目录绑定，无法读取音频")
    wav_path = Path(resolved)

    wav_dur_s = min(12.0, float(Fraction(sample_count, sample_rate)))
    pattern = _decode_wav_head(wav_path, wav_dur_s, channel)
    if pattern.size < SR:
        return {
            "contract": CONTRACT,
            "authority": False,
            "matched": False,
            "media_id": media_id,
            "channel": channel,
            "window_seconds": window_seconds,
            "reason": "无法解码该录音头部音频（可能时长过短或文件损坏）",
        }

    center_sec = float(Fraction(center_frame, 1) * Fraction(denominator, numerator))
    win_lo_sec = max(0.0, center_sec - window_seconds)
    win_hi_sec = center_sec + window_seconds

    from .multicam_sync_engine import resolve_sync_audio_dir

    work = output_dir / ".multicam-sync" / "work"
    audio_dir = resolve_sync_audio_dir(output_dir)
    days = [str(d) for d in (report.get("days") or []) if str(d)]
    clocks_path = work / "recording_reference_clocks.json"
    clocks = {}
    if clocks_path.is_file():
        try:
            clocks = json.loads(clocks_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            clocks = {}

    best_hit: dict[str, Any] | None = None
    refs_checked = 0
    shift_sec = 0.0
    for day in days:
        tsv = work / f"positions_{day}_compressed.tsv"
        if not tsv.is_file():
            continue
        with tsv.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle, delimiter="\t"))
        if not rows:
            continue
        valid = [r for r in rows if float(r.get("dur") or 0) > 0]
        if not valid:
            continue
        day_start = min(float(r["pos"]) for r in valid)
        day_end = max(float(r["pos"]) + float(r["dur"]) for r in valid)
        day_span = max(0.0, day_end - day_start)
        for r in valid:
            cam = str(r.get("cam") or "?")
            if cam == "?":
                continue
            clip_start = max(0.0, float(r["pos"]) - day_start + shift_sec)
            clip_dur = float(r["dur"])
            clip_end = clip_start + clip_dur
            if clip_end < win_lo_sec or clip_start > win_hi_sec:
                continue
            f32_path = audio_dir / f"{r['id']}.f32"
            if not f32_path.is_file():
                f32_path = work / "audio" / f"{r['id']}.f32"
            if not f32_path.is_file():
                continue
            refs_checked += 1
            mm = np.memmap(f32_path, mode="r", dtype="<f4")
            lo_s = max(0.0, win_lo_sec - clip_start)
            hi_s = min(clip_dur, win_hi_sec - clip_start)
            lo_idx = max(0, int(lo_s * SR))
            hi_idx = min(mm.size, int(hi_s * SR))
            if hi_idx - lo_idx <= pattern.size + 4:
                del mm
                continue
            excerpt = np.array(mm[lo_idx:hi_idx], copy=True)
            del mm
            peak_ref = float(np.max(np.abs(excerpt), initial=0.0))
            if peak_ref > 0:
                excerpt = excerpt / max(1.0, peak_ref)
            match = _match_local(excerpt, pattern)
            if match is None:
                continue
            win_idx, corr, alt = match
            if corr < 0.45:
                continue
            matched_sec = clip_start + (lo_idx + win_idx) / SR
            margin = round(corr - alt, 4)
            if best_hit is None or corr > best_hit["correlation"]:
                best_hit = {
                    "matched_camera": cam,
                    "matched_sec": matched_sec,
                    "correlation": round(corr, 4),
                    "alternate_correlation": round(alt, 4),
                    "margin": margin,
                }
        shift_sec += day_span

    if refs_checked == 0:
        return {
            "contract": CONTRACT,
            "authority": False,
            "matched": False,
            "media_id": media_id,
            "channel": channel,
            "window_seconds": window_seconds,
            "reason": "当前播放头附近 ±15 秒无可用机位参考音频缓存",
        }
    if best_hit is None:
        return {
            "contract": CONTRACT,
            "authority": False,
            "matched": False,
            "media_id": media_id,
            "channel": channel,
            "window_seconds": window_seconds,
            "reason": "附近窗口未检测到明显一致的声波峰，请移动播放头后重试或手动定位",
        }

    suggested_at = int(round(best_hit["matched_sec"] * numerator / denominator))
    suggested_at = max(0, min(max(0, master_frames - rec_frames), suggested_at))
    corr = best_hit["correlation"]
    margin = best_hit["margin"]
    confidence = "high" if corr >= 0.65 and margin >= 0.15 else ("medium" if corr >= 0.52 else "low")
    return {
        "contract": CONTRACT,
        "authority": False,
        "matched": True,
        "media_id": media_id,
        "suggested_at_frame": suggested_at,
        "matched_camera": best_hit["matched_camera"],
        "correlation": corr,
        "alternate_correlation": best_hit["alternate_correlation"],
        "margin": margin,
        "confidence": confidence,
        "window_seconds": window_seconds,
        "channel": channel,
        "message": f"在 {best_hit['matched_camera']} 机位附近找到声波匹配（相关性 {corr:.2f}），建议先开声相分裂试听再确认。",
        "reason": "",
    }


__all__ = ["CONTRACT", "suggest_recording_near_playhead"]
