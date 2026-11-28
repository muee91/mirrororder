from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
from scipy.signal import butter, lfilter

from script_organizer.recording_force_match import SR as FM_SR, _match_local


def _load_sync_module(tmp_path: Path):
    import sys
    from types import SimpleNamespace

    fake_pc = SimpleNamespace(get_config=lambda: SimpleNamespace(WORK=str(tmp_path / "work"), fps=25.0, cam_list=["A", "B"]))
    old = sys.modules.get("project_config")
    sys.modules["project_config"] = fake_pc  # type: ignore[assignment]
    try:
        sync_path = Path(__file__).resolve().parents[1] / "vendor" / "multicam-audio-sync" / "scripts" / "sync.py"
        spec = importlib.util.spec_from_file_location("vendor_sync", sync_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if old is None:
            sys.modules.pop("project_config", None)
        else:
            sys.modules["project_config"] = old


def test_gcc_phat_sign_convention_positive_and_negative(tmp_path: Path) -> None:
    sync = _load_sync_module(tmp_path)
    sr = sync.SR
    rng = np.random.default_rng(11)
    base = rng.normal(0.0, 0.3, size=sr * 10).astype(np.float32)

    # b starts 1.25s after a -> pos_a - pos_b = +1.25s? Wait:
    # If common[0:] is b, and a = common[1.25s:], then a_start = b_start + 1.25s -> pos_a - pos_b = +1.25s
    shift_pos = int(round(1.25 * sr))
    a_pos = base[shift_pos : shift_pos + sr * 5]
    b_pos = base[: sr * 6]
    off_pos, conf_pos = sync.corr_offset(a_pos, b_pos, sr=sr)
    assert off_pos is not None
    assert abs(off_pos - 1.25) < 0.002
    assert conf_pos > 10.0

    # Negative offset: a starts 0.875s earlier than b -> pos_a - pos_b = -0.875s
    shift_neg = int(round(0.875 * sr))
    a_neg = base[: sr * 6]
    b_neg = base[shift_neg : shift_neg + sr * 5]
    off_neg, conf_neg = sync.corr_offset(a_neg, b_neg, sr=sr)
    assert off_neg is not None
    assert abs(off_neg - (-0.875)) < 0.002
    assert conf_neg > 10.0


def test_gcc_phat_handles_eq_mismatch_reverb_and_hum(tmp_path: Path) -> None:
    sync = _load_sync_module(tmp_path)
    sr = sync.SR
    rng = np.random.default_rng(22)
    dry = rng.normal(0.0, 0.25, size=sr * 10).astype(np.float64)

    # Camera A: high-pass 400Hz + 50Hz AC hum
    b_hp, a_hp = butter(3, 400.0 / (sr * 0.5), btype="highpass")
    t = np.arange(dry.size) / sr
    cam_a = lfilter(b_hp, a_hp, dry) + 0.15 * np.sin(2 * np.pi * 50.0 * t)

    # Camera B: low-pass 2200Hz + exponential indoor reverb
    b_lp, a_lp = butter(3, 2200.0 / (sr * 0.5), btype="lowpass")
    ir = np.exp(-np.arange(int(0.18 * sr)) / (0.04 * sr))
    ir[0] = 1.0
    cam_b = np.convolve(lfilter(b_lp, a_lp, dry), ir, mode="full")[: dry.size]

    shift = int(round(1.5 * sr))
    a_clip = cam_a[shift : shift + sr * 5].astype(np.float32)
    b_clip = cam_b[: sr * 7].astype(np.float32)
    off, conf = sync.corr_offset(a_clip, b_clip, sr=sr)
    assert off is not None
    assert abs(off - 1.5) < 0.003
    assert conf > 12.0


def test_force_match_local_recovers_reverberated_eq_mismatched_recording() -> None:
    rng = np.random.default_rng(33)
    dry = rng.normal(0.0, 0.25, size=FM_SR * 8).astype(np.float64)
    b_hp, a_hp = butter(3, 450.0 / (FM_SR * 0.5), btype="highpass")
    search = lfilter(b_hp, a_hp, dry).astype(np.float32)

    b_lp, a_lp = butter(3, 2000.0 / (FM_SR * 0.5), btype="lowpass")
    ir = np.exp(-np.arange(int(0.18 * FM_SR)) / (0.04 * FM_SR))
    ir[0] = 1.0
    pat_full = np.convolve(lfilter(b_lp, a_lp, dry), ir, mode="full")[: dry.size]
    start = FM_SR * 2
    pattern = pat_full[start : start + FM_SR * 3].astype(np.float32)

    hit = _match_local(search, pattern)
    assert hit is not None
    win_idx, best, _alt = hit
    assert abs(win_idx - start) <= int(0.01 * FM_SR)
    assert best >= 0.45
