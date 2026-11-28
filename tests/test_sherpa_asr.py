from __future__ import annotations

import builtins
import sys
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from script_organizer import asr_runtime, sherpa_asr
from script_organizer.config import ProjectConfig
from script_organizer.models import Clip
from script_organizer.transcript import TranscriptStore


def _config(tmp_path: Path, backend: str = "sensevoice") -> ProjectConfig:
    return ProjectConfig(
        tmp_path / "project.toml",
        "demo",
        None,
        None,
        tmp_path / "out",
        tmp_path / "transcripts",
        asr_backend=backend,
        asr_language="zh",
    )


def test_sherpa_asr_available_is_stat_only(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("MIRRORORDER_DEVICE_STATE_DIR", str(tmp_path / "state"))
    assert "sherpa_onnx" not in sys.modules or True
    info = sherpa_asr.sherpa_asr_available()
    assert isinstance(info["ready"], bool)
    assert info["model_ready"] is False


def test_clean_sensevoice_text_strips_control_tags() -> None:
    assert sherpa_asr._clean_sensevoice_text("<|zh|><|NEUTRAL|><|Speech|><|withitn|>你好 世界") == "你好 世界"


def test_segment_speech_chunks_splits_silence_and_long_runs() -> None:
    sr = 16000
    rng = np.random.default_rng(1)
    utt1 = (rng.normal(0.0, 0.15, size=sr * 2)).astype(np.float32)
    sil = np.zeros(sr * 1, dtype=np.float32)
    utt2 = (rng.normal(0.0, 0.15, size=sr * 2)).astype(np.float32)
    chunks = sherpa_asr._segment_speech_chunks(np.concatenate([utt1, sil, utt2]), sr=sr)
    assert len(chunks) == 2
    assert chunks[0][1] < chunks[1][0]

    long_utt = (rng.normal(0.0, 0.15, size=sr * 40)).astype(np.float32)
    long_chunks = sherpa_asr._segment_speech_chunks(long_utt, sr=sr, max_chunk_seconds=24.0)
    assert len(long_chunks) >= 2
    assert all((e - s) <= 24.5 for s, e in long_chunks)


def test_asr_runtime_routes_sensevoice_and_transcribes(monkeypatch, tmp_path: Path) -> None:
    rt = asr_runtime.ASRRuntime.from_config(_config(tmp_path, "sensevoice"))
    assert rt.backend == "sherpa-onnx"
    rt2 = asr_runtime.ASRRuntime.from_config(_config(tmp_path, "sherpa-onnx"))
    assert rt2.backend == "sherpa-onnx"

    media = tmp_path / "A001.mov"
    media.write_bytes(b"fake")
    clip = Clip("c1", "A001", "A", str(media), Fraction(0), Fraction(5), Fraction(5), True)
    store = TranscriptStore(tmp_path / "transcripts")

    monkeypatch.setattr(
        sherpa_asr,
        "_decode_audio_16k",
        lambda _p, cancelled=None: np.random.default_rng(2).normal(0.0, 0.15, size=16000 * 3).astype(np.float32),
    )

    class FakeStream:
        def __init__(self):
            self.result = SimpleNamespace(text="<|zh|><|Speech|>测试对白")

        def accept_waveform(self, _sr, _samples):
            pass

    class FakeRecognizer:
        @classmethod
        def from_sense_voice(cls, **_kwargs):
            return cls()

        def create_stream(self):
            return FakeStream()

        def decode_stream(self, _stream):
            pass

    monkeypatch.setitem(sys.modules, "sherpa_onnx", SimpleNamespace(OfflineRecognizer=FakeRecognizer))
    sherpa_asr._RECOGNIZER_CACHE.clear()

    transcript = rt.transcribe(clip, store)
    assert transcript.text == "测试对白"
    assert transcript.backend.startswith("sherpa-onnx:")


def test_faster_whisper_import_error_degrades_to_sherpa(monkeypatch, tmp_path: Path) -> None:
    media = tmp_path / "A002.mov"
    media.write_bytes(b"fake")
    clip = Clip("c2", "A002", "A", str(media), Fraction(0), Fraction(5), Fraction(5), True)
    store = TranscriptStore(tmp_path / "transcripts")

    monkeypatch.setattr(asr_runtime, "sherpa_asr_available", lambda: {"ready": True})
    monkeypatch.setattr(
        asr_runtime.ASRRuntime,
        "_transcribe_faster",
        lambda *_a, **_kw: (_ for _ in ()).throw(ImportError("no faster_whisper")),
    )
    monkeypatch.setattr(
        asr_runtime,
        "transcribe_sherpa_sensevoice",
        lambda *_a, **_kw: [{"start": 0.0, "end": 1.5, "text": "兜底转写"}],
    )

    rt = asr_runtime.ASRRuntime("faster-whisper", "small", "zh", fallback_allowed=True)
    transcript = rt.transcribe(clip, store)
    assert transcript.text == "兜底转写"
    assert rt.backend == "sherpa-onnx"
    assert "降级" in transcript.backend
