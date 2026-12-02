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


def test_discover_tc_prior_handles_late_joining_camera(tmp_path: Path) -> None:
    import pandas as pd

    sync = _load_sync_module(tmp_path)
    audio_dir = tmp_path / "work" / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(77)

    # Cam A starts at 08:00 (28800s) and shoots through 14:00 (50400s).
    # Cam D joins 2 hours late at 10:00 (36000s) with free-run TC ~0s offset.
    a_rows = []
    d_rows = []
    for k in range(6):
        t_a = 28800.0 + k * 3600.0
        aid = f"camA_{k}"
        sig = rng.normal(0.0, 0.25, size=16000 * 14).astype(np.float32)
        sig.tofile(audio_dir / f"{aid}.f32")
        a_rows.append({"id": aid, "day": "D1", "cam": "A", "dur": 14.0, "tc_s": t_a, "anchor_s": t_a, "clipn": k + 1})
        if k >= 2:
            # Cam D starts at k=2 (t=36000s), shifted by +0.25s in real time
            did = f"camD_{k}"
            d_sig = sig[int(0.25 * 16000) : int(12.25 * 16000)]
            d_sig.tofile(audio_dir / f"{did}.f32")
            d_rows.append({"id": did, "day": "D1", "cam": "D", "dur": 12.0, "tc_s": t_a + 0.25, "anchor_s": t_a + 0.25, "clipn": k - 1})

    gA = pd.DataFrame(a_rows)
    gD = pd.DataFrame(d_rows)
    naive_t0_delta = float(gD["tc_s"].iloc[0] - gA["tc_s"].iloc[0])  # +7200.25s (WRONG!)
    assert naive_t0_delta > 7000.0

    discovered = sync.discover_tc_prior(gA, gD, naive_t0_delta)
    assert abs(discovered) < 5.0


def test_joint_fit_clamps_unphysical_drift_and_rejects_noise(tmp_path: Path) -> None:
    sync = _load_sync_module(tmp_path)
    # True offset for Cam B is delta_B(t) = +10e-6 * t + 0.50 (10 ppm drift)
    true_pts = [(30000.0 + k * 5000.0, 10e-6 * (30000.0 + k * 5000.0) + 0.50, 80.0) for k in range(6)]
    # Inject 8 garbage outliers (>50% noise!) with lower confidence
    noise_pts = [(32000.0 + k * 4000.0, -50.0 + k * 13.7, 25.0) for k in range(8)]
    fit = sync.joint_fit({("A", "B"): true_pts + noise_pts}, ["A", "B"])
    a_b, b_b = fit["B"]
    assert abs(a_b) <= sync.MAX_DRIFT_PPM + 1e-12
    # Check evaluated delta at midpoint t=45000s
    pred_mid = a_b * 45000.0 + b_b
    true_mid = 10e-6 * 45000.0 + 0.50
    assert abs(pred_mid - true_mid) < 0.02


def test_refine_positions_per_clip_removes_nonlinear_camera_jitter(tmp_path: Path) -> None:
    import pandas as pd

    sync = _load_sync_module(tmp_path)
    audio_dir = tmp_path / "work" / "audio"
    audio_dir.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(91)

    # 3 overlapping clips with non-linear RTC jitter (+180ms, -240ms, +310ms) + 1 solo clip
    jitters = [0.180, -0.240, 0.310]
    a_rows = []
    b_rows = []
    for k, jitter in enumerate(jitters):
        t0 = 1000.0 + k * 120.0
        base = rng.normal(0.0, 0.25, size=16000 * 24).astype(np.float32)
        aid = f"refA_{k}"
        bid = f"refB_{k}"
        base.tofile(audio_dir / f"{aid}.f32")
        # Cam B truly starts at t0 + 1.0s (so b[0] == base[1.0s]),
        # but its global linear prior pos is off by `jitter`!
        b_audio = base[16000 : 16000 * 19]
        b_audio.tofile(audio_dir / f"{bid}.f32")
        a_rows.append({"id": aid, "day": "D1", "cam": "A", "dur": 24.0, "tc_s": t0, "anchor_s": t0, "clipn": k + 1, "pos": t0})
        b_rows.append({
            "id": bid, "day": "D1", "cam": "B", "dur": 18.0,
            "tc_s": t0 + 1.0 + jitter, "anchor_s": t0 + 1.0 + jitter,
            "clipn": k + 1, "pos": t0 + 1.0 + jitter,
        })

    cams_pos = {"A": pd.DataFrame(a_rows), "B": pd.DataFrame(b_rows)}
    refined = sync.refine_positions_per_clip(cams_pos, ["A", "B"], "A", nproc=1)
    for k in range(len(jitters)):
        true_b_pos = 1000.0 + k * 120.0 + 1.0
        got_b_pos = float(refined["B"].iloc[k]["pos"])
        assert abs(got_b_pos - true_b_pos) < 0.003, f"clip {k}: err={(got_b_pos - true_b_pos)*1000:.2f}ms"
