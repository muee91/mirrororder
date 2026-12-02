from __future__ import annotations

import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import ProjectConfig
from .media_identity import DeviceMediaStore
from .timebase import fcpxml_project_timebase, timebase_fps


@dataclass(frozen=True)
class AlignedWavPlacement:
    media_id: str
    name: str
    track: str
    local_path: str
    master_start: float
    master_end: float
    source_start: float


@dataclass(frozen=True)
class PreparedAlignedAudio:
    wav_path: Path
    tracks: tuple[str, ...]
    coverage_ratio: float


def _read_json(path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _fps_from_project(config: ProjectConfig) -> float:
    sync_file = Path(config.output_dir) / "sync" / "synchronized.fcpxml"
    if sync_file.is_file():
        tb = fcpxml_project_timebase(sync_file)
        if tb.get("status") == "confirmed":
            return timebase_fps(tb, 25.0)
    return 25.0


def _recording_offset_frames(config: ProjectConfig, sync_task_id: str) -> dict[str, int]:
    path = Path(config.output_dir) / "sync" / "manual_offsets.json"
    data = _read_json(path)
    if not data or (sync_task_id and str(data.get("sync_task_id") or "") != sync_task_id):
        return {}
    raw = data.get("recording_offsets")
    if not isinstance(raw, dict):
        return {}
    result: dict[str, int] = {}
    for media_id, item in raw.items():
        if isinstance(item, dict):
            delta = item.get("delta_frames", 0)
        else:
            delta = item
        try:
            result[str(media_id)] = int(delta)
        except (TypeError, ValueError):
            continue
    return result


class AlignedWavIndex:
    """Lookup table from master timeline intervals to aligned external WAV slices.

    When a multicam project has confirmed external wireless/field WAV placements
    (e.g. TX01-TX04), background ASR prefers mixing those clean aligned tracks
    over noisy far-field camera scratch audio, falling back transparently to the
    camera video when WAV coverage is absent or too sparse.
    """

    def __init__(self, placements: list[AlignedWavPlacement], fps: float):
        self.placements = sorted(placements, key=lambda item: (item.master_start, item.track, item.media_id))
        self.fps = fps

    @property
    def available(self) -> bool:
        return bool(self.placements)

    @classmethod
    def load(
        cls,
        config: ProjectConfig,
        workspace_id: str,
        project_id: str,
        device_store: DeviceMediaStore,
        snapshot: Any,
    ) -> "AlignedWavIndex":
        report = _read_json(Path(config.output_dir) / "sync" / "sync_report.json")
        alignment = report.get("recording_alignment")
        if not isinstance(alignment, dict) or alignment.get("status") != "confirmed":
            return cls([], 25.0)
        raw_placements = alignment.get("placements")
        if not isinstance(raw_placements, list) or not raw_placements:
            return cls([], 25.0)

        fps = _fps_from_project(config)
        sync_task_id = str(alignment.get("sync_task_id") or report.get("sync_task_id") or "")
        rec_offsets = _recording_offset_frames(config, sync_task_id)

        resolved_paths: dict[str, str] = {}
        placements: list[AlignedWavPlacement] = []
        for item in raw_placements:
            if not isinstance(item, dict):
                continue
            media_id = str(item.get("media_id") or "").strip()
            if not media_id:
                continue
            at = item.get("at")
            source = item.get("source")
            frames = item.get("frames")
            if not all(isinstance(v, int) for v in (at, source, frames)) or frames <= 0:
                continue
            if media_id not in resolved_paths:
                local = device_store.resolve_from_snapshot(snapshot, {"media_id": media_id}) or ""
                resolved_paths[media_id] = local if (local and Path(local).is_file()) else ""
            local_path = resolved_paths[media_id]
            if not local_path:
                continue
            shifted_at = max(0, at + rec_offsets.get(media_id, 0))
            master_start = shifted_at / fps
            master_end = (shifted_at + frames) / fps
            source_start = max(0, source) / fps
            placements.append(
                AlignedWavPlacement(
                    media_id=media_id,
                    name=str(item.get("name") or media_id),
                    track=str(item.get("track") or "WAV").strip() or "WAV",
                    local_path=local_path,
                    master_start=master_start,
                    master_end=master_end,
                    source_start=source_start,
                )
            )
        return cls(placements, fps)

    def overlapping(
        self,
        window_start: float,
        window_end: float,
        *,
        min_overlap: float = 0.25,
    ) -> list[tuple[AlignedWavPlacement, float, float]]:
        if window_end <= window_start or not self.placements:
            return []
        hits: list[tuple[AlignedWavPlacement, float, float]] = []
        for item in self.placements:
            if item.master_start >= window_end:
                break
            if item.master_end <= window_start:
                continue
            seg_start = max(window_start, item.master_start)
            seg_end = min(window_end, item.master_end)
            if seg_end - seg_start >= min_overlap:
                hits.append((item, seg_start, seg_end))
        return hits

    def coverage_ratio(self, window_start: float, window_end: float) -> float:
        duration = window_end - window_start
        if duration <= 0:
            return 0.0
        overlaps = self.overlapping(window_start, window_end)
        if not overlaps:
            return 0.0
        intervals = sorted((s, e) for _p, s, e in overlaps)
        merged_total = 0.0
        cur_s, cur_e = intervals[0]
        for s, e in intervals[1:]:
            if s <= cur_e:
                cur_e = max(cur_e, e)
            else:
                merged_total += cur_e - cur_s
                cur_s, cur_e = s, e
        merged_total += cur_e - cur_s
        return min(1.0, merged_total / duration)

    def prepare_window_wav(
        self,
        window_start: float,
        window_end: float,
        temp_dir: Path,
        *,
        min_coverage: float = 0.5,
        max_inputs: int = 8,
    ) -> PreparedAlignedAudio | None:
        duration = window_end - window_start
        if duration <= 0.25:
            return None
        overlaps = self.overlapping(window_start, window_end)
        if not overlaps:
            return None
        ratio = self.coverage_ratio(window_start, window_end)
        if ratio < min_coverage:
            return None

        # Keep the longest overlapping segments up to max_inputs so ffmpeg stays fast.
        overlaps.sort(key=lambda entry: (-(entry[2] - entry[1]), entry[0].track, entry[1]))
        chosen = overlaps[:max_inputs]
        chosen.sort(key=lambda entry: (entry[0].track, entry[1]))

        temp_dir.mkdir(parents=True, exist_ok=True)
        fd, raw_path = tempfile.mkstemp(prefix="aligned_asr_", suffix=".wav", dir=temp_dir)
        os.close(fd)
        out_path = Path(raw_path)

        cmd: list[str] = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
        filter_parts: list[str] = []
        mix_labels: list[str] = []
        tracks_seen: list[str] = []

        for idx, (placement, seg_start, seg_end) in enumerate(chosen):
            src_offset = placement.source_start + (seg_start - placement.master_start)
            seg_dur = seg_end - seg_start
            delay_ms = max(0, int(round((seg_start - window_start) * 1000.0)))
            cmd.extend([
                "-ss", f"{src_offset:.6f}",
                "-t", f"{seg_dur:.6f}",
                "-i", placement.local_path,
            ])
            chain = f"[{idx}:a]aformat=sample_rates=16000:channel_layouts=mono"
            if delay_ms > 0:
                chain += f",adelay={delay_ms}|{delay_ms}"
            chain += f"[a{idx}]"
            filter_parts.append(chain)
            mix_labels.append(f"[a{idx}]")
            if placement.track not in tracks_seen:
                tracks_seen.append(placement.track)

        if len(mix_labels) == 1:
            filter_parts.append(f"{mix_labels[0]}apad=whole_dur={duration:.6f}[out]")
        else:
            joined = "".join(mix_labels)
            filter_parts.append(
                f"{joined}amix=inputs={len(mix_labels)}:duration=longest:dropout_transition=0:normalize=0,"
                f"apad=whole_dur={duration:.6f}[out]"
            )

        cmd.extend([
            "-filter_complex", ";".join(filter_parts),
            "-map", "[out]",
            "-t", f"{duration:.6f}",
            "-ar", "16000",
            "-ac", "1",
            "-c:a", "pcm_s16le",
            str(out_path),
        ])

        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
            if proc.returncode != 0 or not out_path.is_file() or out_path.stat().st_size <= 44:
                out_path.unlink(missing_ok=True)
                return None
        except Exception:
            out_path.unlink(missing_ok=True)
            return None

        return PreparedAlignedAudio(
            wav_path=out_path,
            tracks=tuple(tracks_seen),
            coverage_ratio=round(ratio, 3),
        )
