from __future__ import annotations

import json
import struct
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from script_organizer.media_identity import DeviceMediaStore, media_id_for_path
from script_organizer.recording_force_match import CONTRACT as SUGGEST_CONTRACT, suggest_recording_near_playhead
from script_organizer.sync_timeline_runtime import build_sync_timeline
from script_organizer.waveform_runtime import _build_payload, _cached_payload


def _write_wav(path: Path, samples: np.ndarray, sr: int = 16000, channels: int = 1) -> None:
    pcm = np.clip(samples * 32767.0, -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        if channels == 1:
            wf.writeframes(pcm.tobytes())
        else:
            interleaved = np.zeros((pcm.size, channels), dtype="<i2")
            interleaved[:, 0] = pcm
            wf.writeframes(interleaved.tobytes())


def test_sync_triage_and_video_anomalies_read_model(tmp_path: Path) -> None:
    output = tmp_path / "output"
    sync = output / "sync"
    work = output / ".multicam-sync" / "work"
    sync.mkdir(parents=True)
    work.mkdir(parents=True)
    (sync / "synchronized.fcpxml").write_text(
        '<fcpxml><resources><format id="f1" frameDuration="1/25s"/></resources><library><event><project><sequence format="f1"/></project></event></library></fcpxml>',
        encoding="utf-8",
    )
    (output / "material_index.json").write_text(json.dumps({"clips": [{"clip_id": "c1", "media_id": "M_" + "1" * 24}]}), encoding="utf-8")
    (work / "positions_D1_compressed.tsv").write_text(
        "id\tday\tcam\tfile\tdur\ttc\tclipn\tpos\n"
        "c1\tD1\tA\tA001.MOV\t5\t01:00:00:00\t1\t0\n"
        "c2\tD1\t?\tX001.MOV\t5\t\t2\t0\n",
        encoding="utf-8",
    )
    m_locked = "M_" + "a" * 24
    m_review = "M_" + "b" * 24
    m_unmatched = "M_" + "c" * 24
    m_excluded = "M_" + "d" * 24
    (sync / "sync_report.json").write_text(
        json.dumps(
            {
                "status": "completed",
                "sync_task_id": "t1",
                "days": ["D1"],
                "camera_detection": {"contract_version": "camera_detection.v2"},
                "recording_inventory": {
                    "candidates": [
                        {"media_id": m_locked, "name": "R1.WAV", "status": "unverified_candidate"},
                        {"media_id": m_review, "name": "R2.WAV", "status": "unverified_candidate"},
                        {"media_id": m_unmatched, "name": "R3.WAV", "status": "unverified_candidate"},
                        {"media_id": m_excluded, "name": "BGM.WAV", "status": "unverified_candidate", "audio_role_hint": {"role": "music", "sync_eligible": False}},
                    ]
                },
                "recording_alignment": {
                    "status": "confirmed",
                    "sync_task_id": "t1",
                    "confirmation_source": "automatic_waveform.v1",
                    "placements": [{"media_id": m_locked, "name": "R1.WAV", "at": 0, "source": 0, "frames": 50}],
                    "evidence": [
                        {"media_id": m_locked, "waveform": {"evidence": [{"windows": [{"correlation": 0.91, "alternate_correlation": 0.21}]}]}},
                        {"media_id": m_review, "status": "unresolved", "reason": "time_varying_lag"},
                        {"media_id": m_unmatched, "status": "unresolved", "reason": "no_unambiguous_bounded_waveform_match"},
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    project = SimpleNamespace(config=SimpleNamespace(output_dir=output, is_media_directory=True), project_id="p1")
    tasks = [{"task_id": "t1", "type": "multicam_sync", "status": "completed", "created_at": "2026-11-27T00:00:00Z"}]

    tl = build_sync_timeline(project, tasks)
    triage = tl["recordings"]["triage_summary"]
    assert triage == {"locked": 1, "needs_review": 1, "unmatched": 1, "excluded": 1}
    assert tl["anomalies"]["counts"]["unknown_camera"] == 1
    assert tl["anomalies"]["counts"]["missing_timecode"] == 1
    assert tl["anomalies"]["counts"]["recording_needs_review"] == 1
    assert tl["anomalies"]["counts"]["recording_unmatched"] == 1


def test_poly_wav_channel_waveform_and_force_match_proposal_only(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MIRRORORDER_DEVICE_STATE_DIR", str(tmp_path / "device_state"))
    media_root = tmp_path / "media"
    media_root.mkdir()
    rng = np.random.default_rng(7)
    sig = rng.normal(0.0, 0.25, size=16000 * 3).astype(np.float32)
    wav_path = media_root / "SD_001.WAV"
    _write_wav(wav_path, sig, sr=16000, channels=2)
    rec_mid = media_id_for_path(wav_path)

    output = tmp_path / "output"
    sync = output / "sync"
    work = output / ".multicam-sync" / "work"
    audio_dir = work / "audio"
    sync.mkdir(parents=True)
    audio_dir.mkdir(parents=True)

    ref_sig = np.concatenate([np.zeros(16000 * 2, dtype=np.float32), sig, np.zeros(16000 * 2, dtype=np.float32)])
    (audio_dir / "c_a1.f32").write_bytes(ref_sig.astype("<f4").tobytes())
    (work / "positions_D1_compressed.tsv").write_text("id\tcam\tpos\tdur\tfile\ttc\tclipn\n" "c_a1\tA\t0.0\t7.0\tA001.MOV\t01:00:00:00\t1\n", encoding="utf-8")
    (sync / "synchronized.fcpxml").write_text(
        '<fcpxml><resources><format id="f1" frameDuration="1/25s"/></resources><library><event><project><sequence format="f1"/></project></event></library></fcpxml>',
        encoding="utf-8",
    )
    report_path = sync / "sync_report.json"
    report_data = {
        "status": "completed",
        "sync_task_id": "t1",
        "days": ["D1"],
        "camera_detection": {"contract_version": "camera_detection.v2"},
        "recording_inventory": {
            "candidates": [{"media_id": rec_mid, "name": "SD_001.WAV", "status": "unverified_candidate", "sample_rate": 16000, "sample_count": sig.size, "channels": 2}]
        },
    }
    report_path.write_text(json.dumps(report_data), encoding="utf-8")
    (output / "material_index.json").write_text(json.dumps({"clips": [{"clip_id": "c_a1", "media_id": "M_" + "1" * 24}]}), encoding="utf-8")

    store = DeviceMediaStore()
    store.scan("ws1", "p1", {"clips": [{"media_id": rec_mid, "name": "SD_001.WAV"}]}, [str(media_root)])

    config = SimpleNamespace(output_dir=output, is_media_directory=True, media_roots=(media_root,))
    project = SimpleNamespace(config=config, project_id="p1", workspace_id="ws1")
    tasks = [{"task_id": "t1", "type": "multicam_sync", "status": "completed", "created_at": "2026-11-27T00:00:00Z"}]

    # Channel 0 waveform builds and caches separately without touching media on GET
    assert _cached_payload(project, f"sync-recording:{rec_mid}", 64, 0) is None
    built = _build_payload(config, "ws1", "p1", f"sync-recording:{rec_mid}", 64, channel=0)
    assert built["channel"] == 0
    assert built["channel_count"] == 2
    assert len(built["peaks"]) == 64
    assert _cached_payload(project, f"sync-recording:{rec_mid}", 64, 0) is not None

    # Force-match returns proposal near 2.0s (frame 50 at 25fps) without mutating sync_report.json
    before = report_path.read_text(encoding="utf-8")
    suggestion = suggest_recording_near_playhead(project, tasks, {"media_id": rec_mid, "center_frame": 45, "window_seconds": 10, "channel": 0})
    assert suggestion["contract"] == SUGGEST_CONTRACT
    assert suggestion["authority"] is False
    assert suggestion["matched"] is True
    assert abs(suggestion["suggested_at_frame"] - 50) <= 2
    assert report_path.read_text(encoding="utf-8") == before
