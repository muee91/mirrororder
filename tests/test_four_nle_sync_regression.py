from __future__ import annotations

import csv
import json
import shutil
import subprocess
import wave
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from script_organizer.analysis_runtime import analyze
from script_organizer.config import ProjectConfig
from script_organizer.media_identity import DeviceMediaStore
from script_organizer.multicam_sync_engine import purge_sync_audio_cache, run_multicam_sync
from script_organizer.nle_delivery.resolve_plan import build_resolve_plan
from script_organizer.sync_timeline_runtime import build_sync_timeline
from script_organizer.tasks_v2 import _sync_analysis_config


def _write_wav(path: Path, samples: np.ndarray, sr: int = 48_000) -> None:
    pcm = np.clip(samples * 32767.0, -32768.0, 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def _master_signal(duration_s: float = 16.0, sr: int = 48_000) -> np.ndarray:
    rng = np.random.default_rng(20261210)
    n = int(round(duration_s * sr))
    t = np.arange(n, dtype=np.float64) / sr
    # Speech-band broadband texture + sharp transients so GCC-PHAT is unambiguous.
    base = 0.25 * rng.standard_normal(n)
    base += 0.22 * np.sin(2.0 * np.pi * 430.0 * t) * (0.5 + 0.5 * np.sin(2.0 * np.pi * 2.7 * t))
    base += 0.18 * np.sin(2.0 * np.pi * 1180.0 * t) * (0.5 + 0.5 * np.cos(2.0 * np.pi * 4.1 * t))
    for sec in range(1, int(duration_s) - 1):
        idx = int(sec * sr)
        base[idx : idx + 240] += 0.45 * np.hanning(240)
    peak = float(np.max(np.abs(base))) or 1.0
    return (base / peak * 0.75).astype(np.float32)


def _encode_clip(
    ffmpeg: str,
    wav_path: Path,
    out_mp4: Path,
    *,
    duration_s: float,
    timecode: str,
) -> None:
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-v",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=black:s=320x180:r=25:d={duration_s}",
        "-i",
        str(wav_path),
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-ac",
        "1",
        "-timecode",
        timecode,
        "-shortest",
        str(out_mp4),
    ]
    subprocess.run(cmd, check=True)


def test_four_nle_synthetic_sync_regression(monkeypatch, tmp_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg/ffprobe unavailable")

    monkeypatch.setenv("MIRRORORDER_DATA_DIR", str(tmp_path / "app_data"))
    monkeypatch.setenv("MIRRORORDER_DEVICE_STATE_DIR", str(tmp_path / "app_data"))

    sr = 48_000
    master = _master_signal(16.0, sr)
    proj = tmp_path / "proj"
    media = proj / "media" / "D1"
    tmp_wav = tmp_path / "tmp_wav"
    tmp_wav.mkdir(parents=True)

    # A: 0.00s..12.00s (TC 10:00:00:00)
    # B: 2.00s..12.00s (TC 10:00:02:04 -> intentional 4-frame TC bias)
    # C: 3.00s..11.00s (TC 10:00:03:00)
    specs = [
        ("A/A001C001.mp4", 0.0, 12.0, "10:00:00:00"),
        ("B/B001C001.mp4", 2.0, 10.0, "10:00:02:04"),
        ("C/C001C001.mp4", 3.0, 8.0, "10:00:03:00"),
    ]
    for rel, start_s, dur_s, tc in specs:
        seg = master[int(round(start_s * sr)) : int(round((start_s + dur_s) * sr))]
        wav_file = tmp_wav / (Path(rel).stem + ".wav")
        _write_wav(wav_file, seg, sr)
        _encode_clip(ffmpeg, wav_file, media / rel, duration_s=dur_s, timecode=tc)

    # Independent WAV TX01_MIC001.wav: 1.00s..11.00s (offset +1.00s = 25 frames @ 25fps)
    rec_dir = proj / "recordings"
    rec_dir.mkdir(parents=True)
    rec_wav = rec_dir / "TX01_MIC001.wav"
    _write_wav(rec_wav, master[int(1.0 * sr) : int(11.0 * sr)], sr)

    proj.mkdir(parents=True, exist_ok=True)
    toml_path = proj / "project.toml"
    toml_path.write_text(
        '[project]\nformat = "mirrororder-project"\nschema_version = 1\nid = "nle_reg"\nname = "NLE回归"\n'
        '[input]\nkind = "media-directory"\n'
        f'[media]\nroots = ["{(proj / "media").as_posix()}", "{rec_dir.as_posix()}"]\n'
        '[output]\ndirectory = "./output"\n',
        encoding="utf-8",
    )
    config = ProjectConfig.from_file(toml_path)
    report = run_multicam_sync(
        config,
        compress_gaps=True,
        sync_context=("ws_nle", "nle_reg", "task_nle_sync_001"),
    )
    assert report["status"] == "completed"

    # 1. Camera sync accuracy < 1 frame (0.04s @ 25fps)
    pos_tsv = config.output_dir / ".multicam-sync" / "work" / "positions_D1_compressed.tsv"
    assert pos_tsv.is_file()
    with pos_tsv.open(encoding="utf-8", newline="") as handle:
        rows = {r["cam"]: float(r["pos"]) for r in csv.DictReader(handle, delimiter="\t")}
    assert abs((rows["B"] - rows["A"]) - 2.0) < 0.04
    assert abs((rows["C"] - rows["A"]) - 3.0) < 0.04

    # 2. Recording alignment accuracy < 1 frame (25 ± 1 frames)
    alignment = report.get("recording_alignment") or {}
    assert alignment.get("status") == "confirmed"
    placements = alignment.get("placements") or []
    assert len(placements) == 1
    assert abs(int(placements[0]["at"]) - 25) <= 1

    # 3. FCPXML
    fcpxml_path = Path(report["fcpxml"])
    assert fcpxml_path.is_file()
    assert ET.parse(fcpxml_path).getroot().tag == "fcpxml"

    # 4. Premiere XMEML
    premiere_path = Path(report["premiere_xml"])
    assert premiere_path.is_file()
    assert ET.parse(premiere_path).getroot().tag == "xmeml"

    # 5. CapCut FCPXML + Draft
    assert Path(report["capcut_fcpxml"]).is_file()
    assert Path(report["capcut_draft"]).exists()

    # 6. DaVinci Resolve plan
    analysis = analyze(_sync_analysis_config(config), workspace_id="ws_nle", project_id="nle_reg")
    index_payload = dict(analysis.get("index") or {})
    clips = list(index_payload.get("clips") or [])
    clips.append({"media_id": placements[0]["media_id"], "name": "TX01_MIC001.wav"})
    index_payload["clips"] = clips
    store = DeviceMediaStore()
    store.scan("ws_nle", "nle_reg", index_payload, [str(proj / "media"), str(rec_dir)])
    project_obj = SimpleNamespace(config=config, project_id="nle_reg", workspace_id="ws_nle")
    tasks = [{"task_id": "task_nle_sync_001", "type": "multicam_sync", "status": "completed"}]
    plan = build_resolve_plan(project_obj, tasks, store, lambda: False)
    assert plan["sync_task_id"] == "task_nle_sync_001"
    assert len(plan["tracks"]) == 3
    assert len(plan["recordings"]) == 1
    assert plan["recordings"][0]["name"] == "TX01_MIC001.wav"
    assert abs(int(plan["recordings"][0]["at"]) - 25) <= 1

    # 7. 4-layer cache hygiene: .f32 in cache/multicam-sync/audio and purge keeps master ready
    cache_audio = proj / "cache" / "multicam-sync" / "audio"
    assert cache_audio.is_dir() and any(cache_audio.glob("*.f32"))
    purged = purge_sync_audio_cache(config)
    assert purged["reclaimed_bytes"] > 0
    assert purged["kept_sync_master"] is True
    tl = build_sync_timeline(project_obj, tasks)
    assert tl["ready"] is True
