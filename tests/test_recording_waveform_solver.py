from fractions import Fraction

import numpy as np
import pytest

from script_organizer.recording_waveform_solver import WaveformReference, solve_recording_waveform

SR = 8000


def noise(seconds, seed=42):
    return np.random.default_rng(seed).uniform(-0.4, 0.4, SR * seconds).astype(np.float32)


def test_different_cameras_agree_on_exact_timeline_placement():
    common = noise(9)
    beginning = 3 * SR + 123
    original = common[beginning:beginning + 4 * SR]
    references = [
        WaveformReference("A", 100, common),
        WaveformReference("B", SR + 100, -0.6 * common[SR:] + noise(8, 55) * 0.02),
    ]

    result = solve_recording_waveform(original, references, SR)

    assert result["status"] == "aligned"
    assert result["method"] == "waveform_alignment"
    assert result["timeline_start_samples"] == beginning + 100
    assert Fraction(*result["timeline_start_seconds"]) == Fraction(beginning + 100, SR)
    assert result["recording_samples"] == original.size
    assert [len(item["windows"]) for item in result["evidence"]] == [4, 4]


@pytest.mark.parametrize("ambiguous", ["silent", "repeated"])
def test_rejects_silence_and_repeated_events(ambiguous):
    original = np.zeros(4 * SR, dtype=np.float32) if ambiguous == "silent" else np.tile(noise(1), 4)
    source = np.tile(original, 2)
    result = solve_recording_waveform(original, [WaveformReference("A", 0, source), WaveformReference("B", 0, source)], SR)
    assert result["status"] == "unresolved"
    assert "timeline_start_samples" not in result


def test_rejects_inconsistent_camera_coordinates():
    common = noise(8)
    original = common[SR:5 * SR]
    result = solve_recording_waveform(original, [WaveformReference("A", 0, common), WaveformReference("B", 82, common)], SR)
    assert result["reason"] == "cameras_disagree"


def test_rejects_time_varying_lag_even_with_high_local_correlations():
    common = noise(9)
    original = common[SR:5 * SR]
    # Add 8ms delay halfway through one camera waveform without perturbing edge windows.
    split = 3 * SR
    slipped = np.concatenate([common[:split], np.zeros(64, dtype=np.float32), common[split:]])
    result = solve_recording_waveform(original, [WaveformReference("A", 0, common), WaveformReference("B", 0, slipped)], SR)
    assert result["reason"] == "time_varying_lag"


def test_rejects_no_full_common_coverage_and_duplicate_camera():
    common = noise(9)
    original = common[SR:5 * SR]
    refs = [WaveformReference("A", 0, common), WaveformReference("B", 2 * SR, common[2 * SR:])]
    assert solve_recording_waveform(original, refs, SR)["status"] == "unresolved"
    refs[1] = WaveformReference("a ", 0, common)
    assert solve_recording_waveform(original, refs, SR)["reason"] == "duplicate_camera"


def test_rejects_unbounded_input_and_nan():
    ref = noise(5)
    refs = [WaveformReference("A", 0, ref), WaveformReference("B", 0, ref)]
    assert solve_recording_waveform(np.zeros(121 * SR, dtype=np.float32), refs, SR)["reason"] == "unsupported_recording"
    ref[10] = np.nan
    assert solve_recording_waveform(noise(4), refs, SR)["reason"] == "unsupported_reference_or_insufficient_coverage"


def long_fixture():
    # Reference clips are much shorter than the continuous 148s WAV and staggered
    # both across anchor positions and between cameras.
    common = noise(148, 61)
    head = 9 * SR + 202
    anchors = [0, 34, 72, 106, 144]
    windows = [(start * SR, common[start * SR:(start + 4) * SR]) for start in anchors]
    refs = []
    for index, (start, audio) in enumerate(windows):
        refs.append(WaveformReference("A", head + start - 600, np.r_[noise(1, index)[:600], audio, noise(1, index + 200)]))
        refs.append(WaveformReference("B", head + start - 1100, np.r_[noise(1, index + 20)[:1100], audio, noise(1, index + 220)]))
    return windows, common.size, refs, head


def test_long_distributed_anchors_align_without_full_source_or_camera_decode():
    from script_organizer.recording_waveform_solver import solve_long_recording

    windows, count, refs, head = long_fixture()
    result = solve_long_recording(windows, count, refs, SR)
    assert result["status"] == "aligned"
    assert result["scope"] == "dispersed_anchors_continuous_pcm"
    assert result["timeline_start_samples"] == head
    assert result["timeline_start_seconds"] == [36101, 4000]
    assert result["anchor_count"] == 5
    assert all(anchor["independent_camera_count"] == 2 for anchor in result["evidence"])


@pytest.mark.parametrize("problem,reason", [
    ("head", "insufficient_dispersed_anchors"),
    ("tail", "insufficient_dispersed_anchors"),
    ("silence", "insufficient_anchor_corroboration"),
    ("repeated", "ambiguous_camera_position"),
    ("drift", "time_varying_lag"),
    ("missing_camera", "insufficient_anchor_corroboration"),
    ("budget", "budget_incomplete"),
])
def test_long_solver_rejects_unproven_global_alignment(problem, reason, monkeypatch):
    from script_organizer import recording_waveform_solver as solver

    windows, count, refs, _ = long_fixture()
    if problem == "head":
        windows[0] = (2 * SR, windows[0][1])
    elif problem == "tail":
        windows[-1] = (windows[-1][0] - 2 * SR, windows[-1][1])
    elif problem == "silence":
        windows[2] = (windows[2][0], np.zeros(4 * SR, dtype=np.float32))
    elif problem == "repeated":
        first = refs[0]
        refs.append(WaveformReference(first.camera, first.timeline_start_samples + 18 * SR, first.samples))
    elif problem == "drift":
        for index in [-2, -1]:
            ref = refs[index]
            refs[index] = WaveformReference(ref.camera, ref.timeline_start_samples + SR // 100, ref.samples)
    elif problem == "missing_camera":
        refs.pop(-1)
    else:
        clock = iter([0.0, 46.0])
        monkeypatch.setattr(solver, "monotonic", lambda: next(clock))

    result = solver.solve_long_recording(windows, count, refs, SR)
    assert result["reason"] == reason
    assert "timeline_start_samples" not in result


def test_distributed_solver_accepts_exactly_twenty_seconds_in_five_windows():
    from script_organizer.recording_waveform_solver import solve_long_recording

    source = noise(20)
    windows = [(start, source[start:start + 4 * SR]) for start in range(0, source.size, 4 * SR)]
    result = solve_long_recording(
        windows, source.size, [WaveformReference("A", 5, source), WaveformReference("B", 5, -source)], SR,
    )
    assert result["status"] == "aligned"
    assert result["anchor_count"] == 5 and result["timeline_start_samples"] == 5
    assert solve_long_recording(windows, source.size - 1, [], SR)["reason"] == "unsupported_recording"


def test_timecode_guided_gcc_phat_aligns_with_subframe_accuracy_and_rejects_mismatch(tmp_path):
    from script_organizer.recording_waveform_solver import solve_timecode_guided_gcc_phat

    sr16 = 16000
    rng = np.random.default_rng(77)
    # 60s continuous scene audio at 16kHz; lavalier WAV starts at virtual_t=100.25s (1604000 samples)
    scene_16k = rng.uniform(-0.5, 0.5, 60 * sr16).astype(np.float32)
    wav_start_16k = 100 * sr16 + 4000  # 100.25s
    wav_16k = scene_16k[5 * sr16 : 45 * sr16]  # 40s lavalier WAV
    wav_8k = wav_16k[::2]

    # Two independent cameras A and B covering different overlapping slices with small room noise
    cam_a_path = tmp_path / "cam_a.f32"
    cam_b_path = tmp_path / "cam_b.f32"
    cam_a_audio = (scene_16k[10 * sr16 : 30 * sr16] * 0.7 + rng.normal(0, 0.03, 20 * sr16)).astype("<f4")
    cam_b_audio = (scene_16k[15 * sr16 : 38 * sr16] * -0.5 + rng.normal(0, 0.03, 23 * sr16)).astype("<f4")
    cam_a_audio.tofile(cam_a_path)
    cam_b_audio.tofile(cam_b_path)

    clips = [
        {
            "camera": "A",
            "timeline_start_samples": wav_start_16k + 5 * sr16,
            "duration_s": 20.0,
            "cache_path": cam_a_path,
        },
        {
            "camera": "B",
            "timeline_start_samples": wav_start_16k + 10 * sr16,
            "duration_s": 23.0,
            "cache_path": cam_b_path,
        },
    ]

    # Prior clock is off by +14 seconds — timecode-guided GCC-PHAT must recover exact start within <= 2ms (32 samples)
    res = solve_timecode_guided_gcc_phat(
        wav_8k,
        wav_16k.size,
        clips,
        prior_virtual_start_s=(wav_start_16k / sr16) + 14.0,
        sample_rate_16k=sr16,
    )
    assert res["status"] == "aligned"
    assert res["scope"] == "continuous_roll_gcc_phat"
    assert abs(res["timeline_start_samples"] - wav_start_16k) <= 32
    assert res["cameras"] == ["A", "B"]

    # Unrelated noise must be cleanly rejected without false positive alignment
    unrelated_8k = rng.uniform(-0.5, 0.5, wav_8k.size).astype(np.float32)
    miss = solve_timecode_guided_gcc_phat(
        unrelated_8k,
        wav_16k.size,
        clips,
        prior_virtual_start_s=wav_start_16k / sr16,
        sample_rate_16k=sr16,
    )
    assert miss["status"] == "unresolved"


def test_wav_clock_hint_overnight_prior_and_compressed_active_spans():
    from script_organizer.recording_auto_alignment import (
        _compressed_active_spans,
        _parse_wav_clock_hint,
        _timecode_prior_candidates,
    )

    date_s, tod_s = _parse_wav_clock_hint(
        {"clock_hint": {"date": "2026-11-13", "creation_time": "01:30:00"}, "sample_rate": 48000}
    )
    assert date_s == "2026-11-13" and tod_s == 5400.0

    # Day 1 ran from 08:00 (28800s) overnight to 03:00 (+86400 + 10800 = 97200s)
    day_layouts = [
        {
            "day": "第一天",
            "physical_zero": Fraction(28800),
            "physical_end": Fraction(68400),
            "virtual_start_s": Fraction(0),
            "calendar_dates": {"2026-11-12", "2026-11-13"},
        }
    ]
    # Clip at overnight 01:30:10 -> physical pos = 86400 + 5410 = 91810 -> virtual_s = 91810 - 28800 = 63010
    refs_by_day = {
        "第一天": [
            {"camera": "A", "virtual_start_s": 63010.0, "virtual_end_s": 63040.0},
        ]
    }
    priors = _timecode_prior_candidates("2026-11-13", tod_s, 120.0, day_layouts, refs_by_day, margin_s=180.0)
    assert len(priors) == 1
    assert abs(priors[0][1] - 63000.0) < 1e-6

    # Continuous WAV [0..100s] spanning two active-camera islands separated by a deleted 30s pause
    rows = [
        {"id": "c1", "pos": "10", "dur": "20"},  # compressed [0..20] -> phys [0..20], delta=0
        {"id": "c2", "pos": "30", "dur": "25"},  # compressed [20..45] -> phys [50..75], delta=-30
    ]
    raw = {
        "c1": {"id": "c1", "pos": "100", "dur": "20"},
        "c2": {"id": "c2", "pos": "150", "dur": "25"},
    }
    spans = _compressed_active_spans(
        rows=rows,
        raw=raw,
        zero=Fraction(10),
        physical_zero=Fraction(100),
        physical_start=Fraction(0),
        physical_end=Fraction(100),
    )
    assert spans == [(Fraction(0), Fraction(20), Fraction(0)), (Fraction(50), Fraction(75), Fraction(-30))]


def test_rigid_rod_device_inference_fit_and_device_track_packing():
    from pathlib import Path
    from script_organizer.recording_auto_alignment import _pack_recording_tracks
    from script_organizer.recording_rigid_rod import (
        fit_rigid_rod_line,
        infer_recording_device,
        predict_rod_phys_s,
    )

    assert infer_recording_device({}, Path("TX01_MIC050_20261112_201749_orig.wav")) == "TX01"
    assert infer_recording_device({}, Path("TX04_MIC001_20261113_134448_orig.wav")) == "TX04"
    assert infer_recording_device({}, Path("original.wav")) == ""

    # Synthetic rod: +12.40s base offset + 25 ppm drift across 10 hours + 1 bad outlier
    true_a = 25e-6
    true_b = 12.40
    anchors = [
        (36000.0 + k * 3600.0, true_b + true_a * (k * 3600.0) + (0.004 if k % 2 == 0 else -0.003), 45.0)
        for k in range(10)
    ]
    anchors.append((50000.0, 999.0, 20.0))  # gross outlier must be rejected
    fit = fit_rigid_rod_line(anchors)
    assert fit is not None
    assert fit["inlier_count"] == 10
    assert fit["mad_s"] < 0.02
    pred = predict_rod_phys_s(fit, 36000.0 + 5 * 3600.0)
    assert abs(pred - (36000.0 + 5 * 3600.0 + true_b + true_a * 5 * 3600.0)) < 0.02

    # Device-grouped track packing keeps TX01 and TX02 on clean dedicated tracks
    packed = _pack_recording_tracks([
        {"media_id": "m1", "at": 0, "source": 0, "frames": 100, "track": "原录音_1", "_device": "TX01"},
        {"media_id": "m2", "at": 50, "source": 0, "frames": 100, "track": "原录音_1", "_device": "TX02"},
        {"media_id": "m3", "at": 120, "source": 0, "frames": 100, "track": "原录音_1", "_device": "TX01"},
        {"media_id": "m4", "at": 0, "source": 0, "frames": 50, "track": "原录音_1", "_device": ""},
    ])
    by_id = {p["media_id"]: p["track"] for p in packed}
    assert by_id == {"m1": "TX01", "m2": "TX02", "m3": "TX01", "m4": "原录音_1"}


