from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

from script_organizer.aligned_audio_asr import AlignedWavIndex, AlignedWavPlacement
from script_organizer.sync_timeline_runtime import _build_spot_checks, _format_master_tc


def _write_tone_wav(path: Path, *, duration: float = 3.0, sr: int = 48000, freq: float = 440.0) -> None:
    count = int(duration * sr)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        frames = bytearray()
        for i in range(count):
            sample = int(12000 * math.sin(2.0 * math.pi * freq * i / sr))
            frames.extend(struct.pack("<h", sample))
        wf.writeframes(bytes(frames))


def test_aligned_wav_index_mixes_clean_window_and_enforces_coverage(tmp_path: Path) -> None:
    tx01 = tmp_path / "TX01.wav"
    tx02 = tmp_path / "TX02.wav"
    _write_tone_wav(tx01, duration=6.0, freq=440.0)
    _write_tone_wav(tx02, duration=6.0, freq=660.0)

    index = AlignedWavIndex(
        [
            AlignedWavPlacement(
                media_id="M_" + "1" * 24,
                name="TX01.wav",
                track="TX01",
                local_path=str(tx01),
                master_start=10.0,
                master_end=16.0,
                source_start=0.0,
            ),
            AlignedWavPlacement(
                media_id="M_" + "2" * 24,
                name="TX02.wav",
                track="TX02",
                local_path=str(tx02),
                master_start=11.0,
                master_end=17.0,
                source_start=0.0,
            ),
        ],
        fps=50.0,
    )

    # Sparse coverage (<50%) should safely return None so ASR falls back to camera audio.
    assert index.prepare_window_wav(0.0, 12.0, tmp_path / "tmp") is None

    # Full coverage should mix TX01 + TX02 into a 16kHz mono WAV matching the requested 4.0s duration.
    prepared = index.prepare_window_wav(10.5, 14.5, tmp_path / "tmp")
    assert prepared is not None
    assert prepared.tracks == ("TX01", "TX02")
    assert prepared.coverage_ratio == 1.0
    assert prepared.wav_path.is_file()
    with wave.open(str(prepared.wav_path), "rb") as out_wf:
        assert out_wf.getnchannels() == 1
        assert out_wf.getframerate() == 16000
        dur = out_wf.getnframes() / out_wf.getframerate()
        assert abs(dur - 4.0) < 0.05


def test_spot_checks_selects_days_gaps_and_low_confidence_wavs() -> None:
    tracks = [
        {
            "track_id": "camera-A",
            "camera": "A",
            "clips": [
                {"clip_id": "C_1", "name": "A001.mp4", "timeline_start": 0.0, "duration": 30.0},
                # 30-minute mid-day gap
                {"clip_id": "C_2", "name": "A002.mp4", "timeline_start": 1830.0, "duration": 40.0},
                # 6-hour overnight gap -> Day 2
                {"clip_id": "C_3", "name": "A003.mp4", "timeline_start": 23470.0, "duration": 25.0},
            ],
        },
        {
            "track_id": "camera-B",
            "camera": "B",
            "clips": [
                {"clip_id": "C_4", "name": "B001.mp4", "timeline_start": 0.5, "duration": 29.0},
            ],
        },
    ]
    recordings = {
        "placements": [
            {"media_id": "M_" + "a" * 24, "name": "TX01_low.wav", "track": "TX01", "at": 1500, "source": 0, "frames": 500},
            {"media_id": "M_" + "b" * 24, "name": "TX02_high.wav", "track": "TX02", "at": 91600, "source": 0, "frames": 500},
        ],
        "evidence_by_media": {
            "M_" + "a" * 24: {"correlation": 0.24},
            "M_" + "b" * 24: {"correlation": 0.91},
        },
    }
    checks = _build_spot_checks(tracks, recordings, {"fps": 50.0})
    kinds = [item["kind"] for item in checks]
    assert kinds.count("day_first") == 2
    assert "gap_resume" in kinds
    assert "low_confidence_wav" in kinds
    assert checks[0]["master_tc"] == "00:00:00:00"
    assert _format_master_tc(1830.5, 50.0) == "00:30:30:25"
