from __future__ import annotations

import csv
import subprocess
import shutil
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from script_organizer.nle_delivery.sync_audio_delivery import AUDIT_CSV_FILENAME, write_recording_audit_csv
from script_organizer.recording_inventory import discover_recordings
from script_organizer.recording_rigid_rod import (
    SR8,
    _refine_clip_cross_mic_gcc_phat,
    align_device_rods,
    assign_wav_to_day_clock,
    assign_wav_to_day_clock_detailed,
    detect_continuous_split_chains,
    detect_wrapped_midnight_layout,
)


def _wrapped_day_layouts() -> list[dict]:
    """Two shoot days whose raw TSVs wrap at 24h (matching real multi-day overnight shoots)."""
    day1_raw = {
        # Overnight tail (2026-11-13 00:01..04:45 wrapped to 60..17100)
        "d1_o1": {"pos": "63.8", "dur": "60.0"},
        "d1_o2": {"pos": "12600.0", "dur": "300.0"},
        "d1_o3": {"pos": "16800.0", "dur": "300.0"},
        # Daytime body (2026-11-12 08:15..23:59)
        "d1_d1": {"pos": "29700.0", "dur": "300.0"},
        "d1_d2": {"pos": "54000.0", "dur": "300.0"},
        "d1_d3": {"pos": "86300.0", "dur": "155.0"},
    }
    day2_raw = {
        # Overnight tail (2026-11-14 00:04..03:50 wrapped to 278..13800)
        "d2_o1": {"pos": "278.9", "dur": "600.0"},
        "d2_o2": {"pos": "13200.0", "dur": "600.0"},
        # Daytime body (2026-11-13 11:38..23:50)
        "d2_d1": {"pos": "41880.0", "dur": "300.0"},
        "d2_d2": {"pos": "65000.0", "dur": "300.0"},
        "d2_d3": {"pos": "85770.0", "dur": "20.0"},
    }
    return [
        {
            "day": "第一天",
            "raw": day1_raw,
            "physical_zero": Fraction(638, 10),
            "physical_end": Fraction(863912, 10),
            "virtual_start_s": Fraction(0),
            "primary_date": "2026-11-12",
            "calendar_dates": {"2026-11-12", "2026-11-13"},
            "wrapped_midnight": detect_wrapped_midnight_layout(day1_raw),
        },
        {
            "day": "第二天",
            "raw": day2_raw,
            "physical_zero": Fraction(2789, 10),
            "physical_end": Fraction(855111, 10),
            "virtual_start_s": Fraction(90000),
            "primary_date": "2026-11-13",
            "calendar_dates": {"2026-11-13", "2026-11-14"},
            "wrapped_midnight": detect_wrapped_midnight_layout(day2_raw),
        },
    ]


def test_wrapped_midnight_assigns_overnight_tail_and_midnight_straddle() -> None:
    layouts = _wrapped_day_layouts()
    assert layouts[0]["wrapped_midnight"] is not None
    assert layouts[1]["wrapped_midnight"] is not None

    # 2026-11-13 03:31:47 must map to Day 1 overnight tail, NEVER Day 2
    res_overnight = assign_wav_to_day_clock_detailed("2026-11-13", 3 * 3600 + 31 * 60 + 47, 1800.0, layouts)
    assert res_overnight is not None
    day_key, phys_clk, chrono_clk = res_overnight
    assert day_key == "第一天"
    assert abs(phys_clk - (3 * 3600 + 31 * 60 + 47)) < 1e-6
    assert abs(chrono_clk - (86400 + 3 * 3600 + 31 * 60 + 47)) < 1e-6

    # 2026-11-13 09:00:00 (hotel/off-set before Day 2 starts at 11:38) must NOT jump onto Day 1 daytime
    assert assign_wav_to_day_clock("2026-11-13", 9 * 3600, 600.0, layouts) is None

    # 2026-11-13 23:51:47 (30 min roll straddling midnight into 2026-11-14 00:04..00:21) -> Day 2 wrapped shift
    res_straddle = assign_wav_to_day_clock_detailed("2026-11-13", 23 * 3600 + 51 * 60 + 47, 1800.0, layouts)
    assert res_straddle is not None
    day2_key, phys2, chrono2 = res_straddle
    assert day2_key == "第二天"
    assert abs(phys2 - (23 * 3600 + 51 * 60 + 47 - 86400.0)) < 1e-6
    assert abs(chrono2 - (23 * 3600 + 51 * 60 + 47)) < 1e-6

    # 2026-11-14 02:10:00 -> Day 2 overnight tail
    res_d2_ov = assign_wav_to_day_clock_detailed("2026-11-14", 2 * 3600 + 10 * 60, 1200.0, layouts)
    assert res_d2_ov is not None
    assert res_d2_ov[0] == "第二天"
    assert res_d2_ov[2] > 86400.0


def test_unwrapped_midnight_layout_still_assigns_overnight_past_86400() -> None:
    raw = {
        "c1": {"pos": "29700.0", "dur": "300.0"},
        "c2": {"pos": "99000.0", "dur": "600.0"},  # 27:30:00 (03:30 next morning)
    }
    assert detect_wrapped_midnight_layout(raw) is None
    layouts = [
        {
            "day": "第一天",
            "raw": raw,
            "physical_zero": Fraction(29700),
            "physical_end": Fraction(70000),
            "virtual_start_s": Fraction(0),
            "primary_date": "2026-11-12",
            "calendar_dates": {"2026-11-12", "2026-11-13"},
            "wrapped_midnight": None,
        }
    ]
    res = assign_wav_to_day_clock_detailed("2026-11-13", 3 * 3600 + 30 * 60, 1800.0, layouts)
    assert res == ("第一天", 99000.0, 99000.0)
    # 2026-11-13 09:00 must NOT collide with 2026-11-12 09:00
    assert assign_wav_to_day_clock("2026-11-13", 9 * 3600, 600.0, layouts) is None


def test_detect_continuous_split_chains_groups_30min_splits_only() -> None:
    items = [
        {"path": Path("TX03_MIC003_20261113_113601_orig.wav"), "t_clock": 41761.0, "t_chrono": 41761.0, "dur_s": 1800.05},
        {"path": Path("TX03_MIC004_20261113_120602_orig.wav"), "t_clock": 43562.0, "t_chrono": 43562.0, "dur_s": 1800.05},
        {"path": Path("TX03_MIC005_20261113_123602_orig.wav"), "t_clock": 45362.0, "t_chrono": 45362.0, "dur_s": 900.0},
        # Gap of 600s -> new roll
        {"path": Path("TX03_MIC006_20261113_130102_orig.wav"), "t_clock": 46862.0, "t_chrono": 46862.0, "dur_s": 300.0},
    ]
    chains = detect_continuous_split_chains(items)
    assert chains == [[0, 1, 2], [3]]


def test_cross_mic_refinement_recovers_sub_10ms_alignment_without_camera_audio() -> None:
    rng = np.random.default_rng(101)
    room_audio = rng.normal(0.0, 0.3, size=SR8 * 120).astype(np.float32)

    # Peer TX02 is locked at virtual_start_s = 1000.0, duration 120s
    # Target TX01 actually starts at virtual_start_s = 1012.375 (12.375s into room_audio),
    # while rod prediction is off by +0.625s (pred_virtual_s = 1013.0)
    true_start_s = 1012.375
    tx01_audio = room_audio[int(12.375 * SR8) : int(72.375 * SR8)]
    tx01_path = Path("TX01_target.wav")
    tx02_path = Path("TX02_peer.wav")

    def fake_decode_slice(path: Path, ss_s: float, dur_s: float) -> np.ndarray:
        buf = tx01_audio if path == tx01_path else room_audio
        i0 = max(0, int(round(ss_s * SR8)))
        i1 = min(buf.size, int(round((ss_s + dur_s) * SR8)))
        return buf[i0:i1].copy()

    refined = _refine_clip_cross_mic_gcc_phat(
        path=tx01_path,
        device="TX01",
        dur_s=60.0,
        pred_virtual_s=1013.0,
        peer_wav_refs=[
            {
                "media_id": "M_tx02",
                "device": "TX02",
                "path": tx02_path,
                "virtual_start_s": 1000.0,
                "virtual_end_s": 1120.0,
                "dur_s": 120.0,
            }
        ],
        decode_slice_8k=fake_decode_slice,
    )
    assert refined is not None
    final_v, conf, peers = refined
    assert abs(final_v - true_start_s) < 0.005
    assert conf >= 16.0
    assert peers == ["TX02"]


def test_align_device_rods_runs_split_chain_propagation_and_exclusion(tmp_path: Path, monkeypatch) -> None:
    """End-to-end check of Step 5 split-chain propagation + zero-camera-overlap exclusion."""
    # Build 4 clips on TX01: MIC001, MIC002, MIC003, MIC004 (MIC002-003-004 are continuous 1800s splits)
    # Camera is active during MIC001, MIC002, MIC003, and NOT during MIC004.
    # MIC001 and MIC002 anchor cleanly; MIC003 is quiet (no camera/peer audio) -> locked via split-chain;
    # MIC004 has zero camera overlap -> cleanly excluded via split-chain.
    import script_organizer.recording_rigid_rod as rod_mod

    sr = 48000
    dur = 1800
    t0 = 36000.0  # 10:00:00
    true_delta = 4.25  # camera physical = wav clock + 4.25s

    candidates = []
    local_paths: dict[str, Path] = {}
    specs = [
        ("M_1", "TX01_MIC001_20261112_100000_orig.wav", "100000", t0),
        ("M_2", "TX01_MIC002_20261112_110000_orig.wav", "110000", t0 + 3600.0),
        ("M_3", "TX01_MIC003_20261112_113000_orig.wav", "113000", t0 + 5400.0),
        ("M_4", "TX01_MIC004_20261112_120000_orig.wav", "120000", t0 + 7200.0),
    ]
    for mid, fname, hhmmss, _clk in specs:
        p = tmp_path / fname
        p.write_bytes(b"stub")
        local_paths[mid] = p
        candidates.append(
            {
                "media_id": mid,
                "name": fname,
                "status": "unverified_candidate",
                "channels": 1,
                "sample_rate": sr,
                "sample_count": dur * sr,
                "clock_hint": {"filename_date": "20261112", "filename_time": hhmmss},
            }
        )

    day_layouts = [
        {
            "day": "第一天",
            "physical_zero": Fraction(35000),
            "physical_end": Fraction(10000),
            "virtual_start_s": Fraction(0),
            "primary_date": "2026-11-12",
            "calendar_dates": {"2026-11-12"},
            "wrapped_midnight": None,
        }
    ]
    # Camera refs only cover MIC001 (phys 36000..37800), MIC002 (39600..41400), MIC003 (41400..43200); NOT MIC004 (43200..45000)
    refs_by_day = {
        "第一天": [
            {"camera": "A", "virtual_start_s": 1000.0, "virtual_end_s": 2800.0, "duration_s": 1800.0, "timeline_start_samples": 16000000, "cache_path": tmp_path / "a1.f32"},
            {"camera": "A", "virtual_start_s": 4600.0, "virtual_end_s": 6400.0, "duration_s": 1800.0, "timeline_start_samples": 73600000, "cache_path": tmp_path / "a2.f32"},
            {"camera": "A", "virtual_start_s": 6400.0, "virtual_end_s": 8200.0, "duration_s": 1800.0, "timeline_start_samples": 102400000, "cache_path": tmp_path / "a3.f32"},
        ]
    }

    def fake_parse(row: dict) -> tuple[str, float | None]:
        hhmmss = row["clock_hint"]["filename_time"]
        return "2026-11-12", float(int(hhmmss[:2]) * 3600 + int(hhmmss[2:4]) * 60 + int(hhmmss[4:6]))

    def fake_decode(*_args) -> np.ndarray:
        return np.zeros(SR8 * 10, dtype=np.float32)

    def fake_solve_tc(_wav, _mc, _nearby, *, prior_virtual_start_s: float, sample_rate_16k: int, **_kw):
        # Only MIC001 (prior ~1000) and MIC002 (prior ~4600) produce waveform anchor hits!
        if 800 <= prior_virtual_start_s <= 2900 or 4400 <= prior_virtual_start_s <= 6500:
            # Make MIC002 hit at exact true_delta + 0.125s (simulating 125ms clock quantization on MIC002)
            offset = true_delta + (0.125 if prior_virtual_start_s > 4000 else 0.0)
            target_16k = round((prior_virtual_start_s + offset) * sample_rate_16k)
            sec = Fraction(target_16k, sample_rate_16k)
            return {
                "status": "aligned",
                "method": "waveform_alignment",
                "scope": "continuous_roll_gcc_phat",
                "timeline_start_samples": target_16k,
                "timeline_start_seconds": [sec.numerator, sec.denominator],
                "confidence": 42.0,
                "cameras": ["A", "B"],
            }
        return {"status": "unresolved", "reason": "weak_or_ambiguous_waveform"}

    def fake_overlap(_layout, lo_s: float, hi_s: float) -> bool:
        # Active cameras end at phys_rel = 8200s (so MIC004 starting at 8204.375s has zero overlap!)
        return min(hi_s, 8200.0) - max(lo_s, 1000.0) >= 1.0

    monkeypatch.setattr(rod_mod, "solve_timecode_guided_gcc_phat", fake_solve_tc)
    monkeypatch.setattr(rod_mod, "_refine_clip_narrow_gcc_phat", lambda **_kw: None)
    monkeypatch.setattr(rod_mod, "_refine_clip_cross_mic_gcc_phat", lambda **_kw: None)
    # Force only MIC001 and MIC002 to be anchors so MIC003 & MIC004 go through Step 3 -> Step 5
    monkeypatch.setattr(rod_mod, "_choose_anchor_indices", lambda _items, max_anchors=8: [0, 1])

    resolved, _devs = align_device_rods(
        candidates=candidates,
        local_paths=local_paths,
        day_layouts=day_layouts,
        refs_by_day=refs_by_day,
        parse_clock_hint=fake_parse,
        decode_full_8k=fake_decode,
        decode_slice_8k=fake_decode,
        has_active_camera_overlap=fake_overlap,
        max_workers=2,
    )

    assert resolved["M_2"]["alignment_basis"] == "rod_anchor_verified"
    assert resolved["M_3"]["status"] == "aligned"
    assert resolved["M_3"]["alignment_basis"] == "rod_split_chain_propagated"
    assert resolved["M_3"]["split_chain_source_media_id"] == "M_2"
    # Exact sample-count chain: M_3 start == M_2 start + 1800s!
    m2_v = float(Fraction(*resolved["M_2"]["timeline_start_seconds"]))
    m3_v = float(Fraction(*resolved["M_3"]["timeline_start_seconds"]))
    assert abs((m3_v - m2_v) - 1800.0) < 1e-4

    assert resolved["M_4"]["status"] == "unresolved"
    assert resolved["M_4"]["alignment_basis"] == "rod_split_chain_outside_camera"
    assert resolved["M_4"]["reason"] == "outside_active_camera_coverage"


def test_empty_wav_discovery_and_audit_csv_export(tmp_path: Path) -> None:
    rec_dir = tmp_path / "recordings"
    rec_dir.mkdir()
    # 0-byte empty WAV
    empty_wav = rec_dir / "TX01_MIC033_20261112_081843_orig.wav"
    empty_wav.write_bytes(b"")

    inv = discover_recordings((rec_dir,), output=tmp_path / "out", roles={}, check_cancelled=lambda: None)
    assert len(inv["candidates"]) == 1
    cand = inv["candidates"][0]
    assert cand["status"] == "invalid_or_empty_audio"
    assert cand["sample_count"] == 0
    assert cand["clock_hint"]["filename_date"] == "20261112"

    # Also test 0-sample header-only IEEE 32-bit float WAV (like DJI Mic 2 32KB BWF header with data size 0)
    if shutil.which("ffprobe"):
        import struct

        hdr_wav = rec_dir / "TX02_MIC023_20261112_202940_orig.wav"
        # RIFF + WAVE + fmt (format=3 IEEE float, 1ch, 48kHz, 32-bit) + data (0 bytes)
        fmt_chunk = struct.pack("<4sIHHIIHH", b"fmt ", 16, 3, 1, 48000, 48000 * 4, 4, 32)
        data_chunk = struct.pack("<4sI", b"data", 0)
        riff = struct.pack("<4sI4s", b"RIFF", 4 + len(fmt_chunk) + len(data_chunk), b"WAVE")
        hdr_wav.write_bytes(riff + fmt_chunk + data_chunk)
        inv2 = discover_recordings((rec_dir,), output=tmp_path / "out", roles={}, check_cancelled=lambda: None)
        by_name = {c["name"]: c for c in inv2["candidates"]}
        assert by_name["TX02_MIC023_20261112_202940_orig.wav"]["status"] == "invalid_or_empty_audio"
        assert by_name["TX02_MIC023_20261112_202940_orig.wav"]["sample_count"] == 0

    # Test audit CSV generation with all categories and zero host paths
    delivery_dir = tmp_path / "delivery"
    alignment = {
        "status": "confirmed",
        "placements": [
            {"media_id": "M_wf", "name": "TX01_MIC001.wav", "track": "TX01", "at": 250, "source": 0, "frames": 500},
            {"media_id": "M_xm", "name": "TX01_MIC002.wav", "track": "TX01", "at": 1000, "source": 0, "frames": 500},
            {"media_id": "M_sc", "name": "TX01_MIC003.wav", "track": "TX01", "at": 1500, "source": 0, "frames": 500},
        ],
        "evidence": [
            {"media_id": "M_wf", "name": "TX01_MIC001.wav", "day": "第一天", "device": "TX01", "waveform": {"alignment_basis": "rod_waveform_refined", "confidence": 38.5, "cameras": ["A", "B"], "rod_residual_ms": -12.3}},
            {"media_id": "M_xm", "name": "TX01_MIC002.wav", "day": "第一天", "device": "TX01", "waveform": {"alignment_basis": "rod_cross_mic_refined", "confidence": 29.0, "cross_mic_peers": ["TX02"], "rod_residual_ms": 8.1}},
            {"media_id": "M_sc", "name": "TX01_MIC003.wav", "day": "第一天", "device": "TX01", "waveform": {"alignment_basis": "rod_split_chain_propagated", "split_chain_source_media_id": "M_xm", "rod_residual_ms": -4.0}},
            {"media_id": "M_out", "name": "TX01_MIC004.wav", "day": "第一天", "device": "TX01", "status": "unresolved", "reason": "outside_active_camera_coverage", "alignment_basis": "rod_split_chain_outside_camera", "split_chain_source_media_id": "M_sc"},
            {"media_id": cand["media_id"], "name": cand["name"], "device": "TX01", "status": "unresolved", "reason": "empty_audio_file"},
        ],
    }
    full_inv = {
        "candidates": [
            {"media_id": "M_wf", "name": "TX01_MIC001.wav", "sample_rate": 48000, "sample_count": 960000, "status": "unverified_candidate"},
            {"media_id": "M_xm", "name": "TX01_MIC002.wav", "sample_rate": 48000, "sample_count": 960000, "status": "unverified_candidate"},
            {"media_id": "M_sc", "name": "TX01_MIC003.wav", "sample_rate": 48000, "sample_count": 960000, "status": "unverified_candidate"},
            {"media_id": "M_out", "name": "TX01_MIC004.wav", "sample_rate": 48000, "sample_count": 960000, "status": "unverified_candidate"},
            cand,
        ]
    }
    summary = write_recording_audit_csv(delivery_dir, alignment=alignment, inventory=full_inv, fps=25.0)
    assert summary is not None
    assert summary["filename"] == AUDIT_CSV_FILENAME
    assert summary["total_files"] == 5
    assert summary["placed_files"] == 3
    assert summary["waveform_verified_files"] == 1
    assert summary["cross_mic_files"] == 1
    assert summary["split_chain_files"] == 1
    assert summary["outside_camera_files"] == 1
    assert summary["empty_audio_files"] == 1

    csv_path = delivery_dir / AUDIT_CSV_FILENAME
    raw_text = csv_path.read_text(encoding="utf-8-sig")
    assert str(tmp_path) not in raw_text
    rows = {r["文件名"]: r for r in csv.DictReader(raw_text.splitlines())}
    assert rows["TX01_MIC001.wav"]["复核状态"] == "已波形精锁"
    assert rows["TX01_MIC002.wav"]["复核状态"] == "已跨麦波形互证"
    assert rows["TX01_MIC003.wav"]["复核状态"] == "已按分卷时钟锁定"
    assert rows["TX01_MIC004.wav"]["复核状态"] == "未上轨-无机位画面"
    assert rows[cand["name"]]["复核状态"] == "未上轨-空文件无采样"


def test_narrow_refine_multi_probe_rescues_silent_midpoint(tmp_path: Path) -> None:
    from script_organizer.recording_rigid_rod import _refine_clip_narrow_gcc_phat

    rng = np.random.default_rng(202)
    sr16 = 16000
    # 120s WAV: first 60s is quiet pause, second 60s has clear speech matching Cam A take 2!
    speech = rng.normal(0.0, 0.25, size=sr16 * 40).astype(np.float32)
    wav_16k = np.zeros(sr16 * 120, dtype=np.float32)
    # True WAV virtual start = 1000.0; rod prediction is off by +0.768s (1000.768)
    true_start_s = 1000.0
    wav_16k[sr16 * 70 : sr16 * 110] = speech

    # Longest overlap clip (50s at t=1005..1055) is pure silence; second overlap (30s at t=1075..1105) has speech
    cam_silent = tmp_path / "camA_silent.f32"
    np.zeros(sr16 * 50, dtype=np.float32).tofile(cam_silent)
    cam_speech = tmp_path / "camA_speech.f32"
    speech[sr16 * 5 : sr16 * 35].tofile(cam_speech)

    day_refs = [
        {"camera": "A", "cache_path": cam_silent, "virtual_start_s": 1005.0, "virtual_end_s": 1055.0, "timeline_start_samples": 1005 * sr16},
        {"camera": "A", "cache_path": cam_speech, "virtual_start_s": 1075.0, "virtual_end_s": 1105.0, "timeline_start_samples": 1075 * sr16},
    ]

    wav_8k_full = wav_16k[::2]

    def fake_decode(_path: Path, ss_s: float, dur_s: float) -> np.ndarray:
        i0 = max(0, int(round(ss_s * SR8)))
        i1 = min(wav_8k_full.size, int(round((ss_s + dur_s) * SR8)))
        return wav_8k_full[i0:i1].copy()

    res = _refine_clip_narrow_gcc_phat(
        path=Path("TX03_MIC018.wav"),
        dur_s=120.0,
        pred_virtual_s=1000.768,
        day_refs=day_refs,
        sample_rate_16k=sr16,
        decode_slice_8k=fake_decode,
    )
    assert res is not None
    refined_v, conf, cams = res
    assert abs(refined_v - true_start_s) < 0.004
    assert conf >= 16.0
    assert cams == ["A"]


def test_narrow_refine_prioritizes_primary_camera_and_rejects_drifted_secondary(tmp_path: Path) -> None:
    from script_organizer.recording_rigid_rod import _refine_clip_narrow_gcc_phat

    rng = np.random.default_rng(303)
    sr16 = 16000
    speech = rng.normal(0.0, 0.25, size=sr16 * 60).astype(np.float32)

    # True WAV starts at virtual_start_s = 2000.0
    true_start_s = 2000.0
    camA_path = tmp_path / "camA.f32"
    camD_path = tmp_path / "camD.f32"
    # Cam A starts at 2005.0 (exact!), duration 40s
    speech[sr16 * 5 : sr16 * 45].tofile(camA_path)
    # Cam D has LONGER overlap (50s at 2002..2052) but is drifted by -140ms!
    speech[sr16 * 2 : sr16 * 52].tofile(camD_path)

    day_refs = [
        {"camera": "A", "cache_path": camA_path, "virtual_start_s": 2005.0, "virtual_end_s": 2045.0, "timeline_start_samples": 2005 * sr16},
        {"camera": "D", "cache_path": camD_path, "virtual_start_s": 2002.0 - 0.140, "virtual_end_s": 2052.0 - 0.140, "timeline_start_samples": int(round((2002.0 - 0.140) * sr16))},
    ]

    wav_8k_full = speech[::2]

    def fake_decode(_path: Path, ss_s: float, dur_s: float) -> np.ndarray:
        i0 = max(0, int(round(ss_s * SR8)))
        i1 = min(wav_8k_full.size, int(round((ss_s + dur_s) * SR8)))
        return wav_8k_full[i0:i1].copy()

    res = _refine_clip_narrow_gcc_phat(
        path=Path("TX01_MIC045.wav"),
        dur_s=60.0,
        pred_virtual_s=2000.400,
        day_refs=day_refs,
        sample_rate_16k=sr16,
        decode_slice_8k=fake_decode,
    )
    assert res is not None
    refined_v, conf, cams = res
    # Must lock onto Cam A (within 4ms), NEVER averaged with drifted Cam D (-70ms)!
    assert abs(refined_v - true_start_s) < 0.004
    assert cams == ["A"]


def test_micro_refine_island_absorbs_camera_a_take_jitter(tmp_path: Path) -> None:
    from script_organizer.recording_auto_alignment import _micro_refine_island_physical_start

    rng = np.random.default_rng(404)
    sr16 = 16000
    wav_16k = rng.normal(0.0, 0.25, size=sr16 * 120).astype(np.float32)
    wav_8k = wav_16k[::2]

    # WAV physical_start = 100.0; Take 2 starts at seg_lo=160.0..190.0.
    # Suppose Camera A had +62ms TC start jitter on Take 2 so its audio actually matches
    # wav_16k at 60.062s into the WAV (i.e. effective physical_start = 99.938s).
    jitter_s = 0.062
    cam_path = tmp_path / "camA_take2.f32"
    start_idx = int(round((60.0 + jitter_s) * sr16))
    wav_16k[start_idx : start_idx + 30 * sr16].tofile(cam_path)

    day_refs = [
        {
            "camera": "A",
            "cache_path": cam_path,
            "virtual_start_s": 5000.0 + 160.0,
            "virtual_end_s": 5000.0 + 190.0,
            "timeline_start_samples": int(round((5000.0 + 160.0) * sr16)),
        }
    ]
    refined = _micro_refine_island_physical_start(
        wav_8k=wav_8k,
        physical_start_s=100.0,
        seg_lo_s=160.0,
        seg_hi_s=190.0,
        virtual_offset_s=5000.0,
        day_refs=day_refs,
        primary_cam="a",
        sample_rate_16k=sr16,
    )
    # Must recover 100.0 - 0.062 = 99.938s within 3ms!
    assert abs(refined - (100.0 - jitter_s)) < 0.003


def test_align_device_rods_rejects_outlier_anchor_and_reroutes_to_narrow_refinement(
    tmp_path: Path, monkeypatch
) -> None:
    import script_organizer.recording_rigid_rod as rod_mod

    rng = np.random.default_rng(505)
    sr16 = 16000
    # 3 consecutive 60s WAVs on TX01: 1000s, 1100s, 1200s (each 60s, no real overlap)
    true_starts = [1000.0, 1100.0, 1200.0]
    paths = [tmp_path / f"TX01_MIC00{i}_20261112_000000.wav" for i in range(3)]
    wavs_8k = {}
    for i, p in enumerate(paths):
        p.write_bytes(b"RIFF")
        wavs_8k[p] = rng.normal(0.0, 0.25, size=SR8 * 60).astype(np.float32)

    cam_paths = []
    day_refs = []
    raw_rows = {}
    for i, ts in enumerate(true_starts):
        cp = tmp_path / f"camA_{i}.f32"
        np.repeat(wavs_8k[paths[i]], 2).astype(np.float32).tofile(cp)
        cam_paths.append(cp)
        day_refs.append(
            {
                "camera": "A",
                "cache_path": cp,
                "virtual_start_s": ts,
                "virtual_end_s": ts + 60.0,
                "timeline_start_samples": int(ts * sr16),
            }
        )
        raw_rows[f"c{i}"] = {"pos": str(ts), "dur": "60.0"}

    day_layouts = [
        {
            "day": "第一天",
            "raw": raw_rows,
            "physical_zero": Fraction(0),
            "physical_end": Fraction(2000),
            "virtual_start_s": Fraction(0),
            "primary_date": "2026-11-12",
            "calendar_dates": {"2026-11-12"},
            "wrapped_midnight": None,
        }
    ]
    candidates = [
        {
            "media_id": f"M_{i}",
            "name": paths[i].name,
            "status": "unverified_candidate",
            "channels": 1,
            "sample_rate": 48000,
            "sample_count": 48000 * 60,
        }
        for i in range(3)
    ]
    local_paths = {f"M_{i}": paths[i] for i in range(3)}

    # Force Step 1 wide search to return a bogus -100s outlier for clip 1 (landing on clip 0!)
    def fake_solve(*args, prior_virtual_start_s: float, **kwargs):
        if abs(prior_virtual_start_s - 1100.0) < 10.0:
            bad_s = 1000.0
            return {
                "status": "aligned",
                "timeline_start_samples": int(bad_s * sr16),
                "timeline_start_seconds": [int(bad_s), 1],
                "confidence": 65.0,
                "cameras": ["A"],
            }
        good_s = round(prior_virtual_start_s)
        return {
            "status": "aligned",
            "timeline_start_samples": int(good_s * sr16),
            "timeline_start_seconds": [int(good_s), 1],
            "confidence": 80.0,
            "cameras": ["A"],
        }

    monkeypatch.setattr(rod_mod, "solve_timecode_guided_gcc_phat", fake_solve)

    resolved, _ = align_device_rods(
        candidates=candidates,
        local_paths=local_paths,
        day_layouts=day_layouts,
        refs_by_day={"第一天": day_refs},
        parse_clock_hint=lambda row: ("2026-11-12", true_starts[int(row["media_id"].split("_")[1])]),
        decode_full_8k=lambda p: wavs_8k[p],
        decode_slice_8k=lambda p, ss, dur: wavs_8k[p][int(ss * SR8) : int((ss + dur) * SR8)].copy(),
        has_active_camera_overlap=lambda *_args: True,
        sample_rate_16k=sr16,
    )

    r1 = resolved["M_1"]
    assert r1["alignment_basis"] == "rod_waveform_refined"
    v1 = float(Fraction(*r1["timeline_start_seconds"]))
    assert abs(v1 - 1100.0) < 0.005


def test_pack_recording_tracks_absorbs_50fps_split_seam_without_overflow_track() -> None:
    from script_organizer.recording_auto_alignment import _pack_recording_tracks

    placements = [
        {"media_id": "M1", "name": "TX01_MIC027.wav", "_device": "TX01", "at": 1000, "source": 0, "frames": 90000},
        {"media_id": "M2", "name": "TX01_MIC028.wav", "_device": "TX01", "at": 90994, "source": 0, "frames": 5000},
    ]
    packed = _pack_recording_tracks(placements, max_seam_frames=12)
    assert [p["track"] for p in packed] == ["TX01", "TX01"]
    assert packed[1]["at"] == 91000
    assert packed[1]["source"] == 6
    assert packed[1]["frames"] == 4994
