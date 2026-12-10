"""Automatic waveform alignment for independent original WAV recordings.

Runs inside the durable sync worker across single- or multi-day shoots,
unbounded candidate counts, and mono/stereo/Poly-WAV (up to 32 channels).
High-confidence waveform matches are placed automatically on packed original
audio tracks without pushing manual offset or per-clip confirmation work onto
editors.
"""
from __future__ import annotations

import csv
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import subprocess
from threading import Lock
from fractions import Fraction
from pathlib import Path
from time import monotonic

import numpy as np

from .media_identity import DeviceMediaStore, media_id_for_path
from .recording_reference_index import normalize_waveform_samples
from .recording_waveform_solver import (
    WaveformReference,
    solve_continuous_roll_gcc_phat,
    solve_long_recording,
    solve_recording_waveform,
    solve_timecode_guided_gcc_phat,
)
from .timebase import fcpxml_project_timebase

SR = 16000
_DAY_GUARD_SECONDS = 3600  # 1-hour empty guard between virtual days so no WAV straddles two days.
_MAX_WAV_CHANNELS = 32


def _normalized(samples):
    return samples / max(1.0, float(np.max(np.abs(samples), initial=0)))


def _process(command, check_cancelled):
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for _ in range(150):
            check_cancelled()
            try:
                out, _err = process.communicate(timeout=0.2)
                if process.returncode:
                    raise ValueError("media_decode_failed")
                return out
            except subprocess.TimeoutExpired:
                continue
        raise ValueError("media_decode_timeout")
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


def _audio_start(path: Path, check_cancelled) -> Fraction:
    data = json.loads(
        _process(
            ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(path)],
            check_cancelled,
        )
    )
    video = next(s for s in data["streams"] if s.get("codec_type") == "video")
    audio = next(s for s in data["streams"] if s.get("codec_type") == "audio")
    # An explicit stream timestamp is needed; metadata absence is not zero.
    return Fraction(audio["start_time"]) - Fraction(video["start_time"])


def _read_position_table(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream, delimiter="\t"))


def _compressed_translation(
    *,
    rows: list[dict[str, str]],
    raw: dict[str, dict[str, str]],
    zero: Fraction,
    physical_zero: Fraction,
    physical_start: Fraction,
    physical_end: Fraction,
) -> tuple[Fraction | None, str]:
    """Prove a single translation from physical time into this compressed master.

    A removed common gap changes that translation; never silently split the
    original WAV to hide a deleted gap.
    """
    offsets: list[Fraction] = []
    for camera_row in rows:
        phys = Fraction(raw[camera_row["id"]]["pos"]) - physical_zero
        dur = Fraction(camera_row["dur"])
        if phys < physical_end and phys + dur > physical_start:
            offsets.append((Fraction(camera_row["pos"]) - zero) - phys)
    if not offsets:
        return None, "outside_active_camera_coverage"
    if max(offsets) - min(offsets) > Fraction(1, SR):
        return None, "crosses_deleted_common_gap"
    return offsets[0], ""


def _micro_refine_island_physical_start(
    *,
    wav_8k: np.ndarray,
    physical_start_s: float,
    seg_lo_s: float,
    seg_hi_s: float,
    virtual_offset_s: float,
    day_refs: list[dict],
    primary_cam: str,
    sample_rate_16k: int = SR,
    max_shift_s: float = 0.25,
) -> float:
    """Sub-250ms per-take acoustic micro-refinement for continuous-roll WAV islands.

    Absorbs both reference-camera per-take TC start jitter (±20–60ms) and crystal
    clock drift across 30-minute continuous WAV rolls without retiming the WAV.
    """
    from .recording_waveform_solver import _gcc_phat_match

    sr8 = 8000
    decim = sample_rate_16k // sr8
    seg_dur = seg_hi_s - seg_lo_s
    if seg_dur < 4.5 or wav_8k.size < 4 * sr8:
        return physical_start_s

    seg_v_lo = virtual_offset_s + seg_lo_s
    seg_v_hi = virtual_offset_s + seg_hi_s

    # Pick up to 2 distinct cameras overlapping this island (primary camera FIRST!)
    cands: list[tuple[int, float, dict]] = []
    for ref in day_refs:
        ov = min(seg_v_hi, float(ref["virtual_end_s"])) - max(seg_v_lo, float(ref["virtual_start_s"]))
        if ov >= 4.0:
            cam_k = str(ref.get("camera") or "").strip().casefold()
            is_prim = 0 if (primary_cam and cam_k == primary_cam) else 1
            cands.append((is_prim, -ov, ref))
    if not cands:
        return physical_start_s
    cands.sort(key=lambda item: (item[0], item[1]))

    picked: list[dict] = []
    seen: set[str] = set()
    for _is_prim, _nov, ref in cands:
        cam_k = str(ref.get("camera") or "").strip().casefold()
        if cam_k in seen:
            continue
        seen.add(cam_k)
        picked.append(ref)
        if len(picked) >= 2:
            break

    # Extract up to 18s centered on the primary camera overlap inside this island
    ref0 = picked[0]
    ov_lo = max(seg_v_lo, float(ref0["virtual_start_s"]))
    ov_hi = min(seg_v_hi, float(ref0["virtual_end_s"]))
    win = min(18.0, max(4.0, ov_hi - ov_lo - 0.5))
    mid_v = 0.5 * (ov_lo + ov_hi)
    slice_v0 = max(ov_lo, min(ov_hi - win, mid_v - 0.5 * win))
    wav_ss = slice_v0 - (virtual_offset_s + physical_start_s)
    w0 = int(round(wav_ss * sr8))
    w1 = w0 + int(round(win * sr8))
    if w0 < 0 or w1 > wav_8k.size or (w1 - w0) < 4 * sr8:
        return physical_start_s
    wav_seg = wav_8k[w0:w1]
    actual_wav_ss = w0 / sr8

    search_pad = max_shift_s + 0.35
    hits: list[tuple[float, float, bool]] = []
    for ref in picked:
        c_start_s = float(ref["timeline_start_samples"]) / sample_rate_16k
        ref_lo_s = max(0.0, (slice_v0 - search_pad) - c_start_s)
        ref_hi_s = (slice_v0 + win + search_pad) - c_start_s
        if ref_hi_s - ref_lo_s < 4.0:
            continue
        try:
            mm = np.memmap(ref["cache_path"], mode="r", dtype="<f4")
            i0 = max(0, int(ref_lo_s * sample_rate_16k))
            i0 = (i0 // decim) * decim
            i1 = min(mm.size, int(ref_hi_s * sample_rate_16k))
            if i1 - i0 < 4 * sample_rate_16k:
                del mm
                continue
            ref_8k = np.array(mm[i0:i1:decim], copy=True)
            del mm
        except OSError:
            continue
        actual_ref_v = c_start_s + i0 / sample_rate_16k
        match = _gcc_phat_match(ref_8k, wav_seg, sr8, full=True)
        if match is None:
            continue
        lag_8k, conf = match
        measured_v = (actual_ref_v + lag_8k / sr8) - actual_wav_ss
        measured_phys = measured_v - virtual_offset_s
        shift = measured_phys - physical_start_s
        if conf >= 20.0 and abs(shift) <= max_shift_s:
            cam_k = str(ref.get("camera") or "").strip().casefold()
            hits.append((measured_phys, float(conf), bool(primary_cam and cam_k == primary_cam)))

    if not hits:
        return physical_start_s
    prim_hits = [h for h in hits if h[2]]
    if prim_hits:
        prim_hits.sort(key=lambda item: -item[1])
        anchor = prim_hits[0][0]
    else:
        hits.sort(key=lambda item: -item[1])
        anchor = hits[0][0]
    agree = [h for h in hits if abs(h[0] - anchor) <= 0.025]
    return float(np.median([h[0] for h in agree]))


def _compressed_active_spans(
    *,
    rows: list[dict[str, str]],
    raw: dict[str, dict[str, str]],
    zero: Fraction,
    physical_zero: Fraction,
    physical_start: Fraction,
    physical_end: Fraction,
) -> list[tuple[Fraction, Fraction, Fraction]]:
    """Project a continuous physical WAV onto contiguous active-camera islands.

    When a continuous lavalier/field WAV spans multiple camera takes separated by
    deleted common pause gaps, return one ``(seg_phys_start, seg_phys_end, delta)``
    span per contiguous compression island so the original unmodified WAV can be
    referenced via exact ``source`` + ``frames`` sub-clips.
    """
    islands: list[tuple[Fraction, list[tuple[Fraction, Fraction]]]] = []
    for camera_row in rows:
        phys = Fraction(raw[camera_row["id"]]["pos"]) - physical_zero
        dur = Fraction(camera_row["dur"])
        seg_lo = max(phys, physical_start)
        seg_hi = min(phys + dur, physical_end)
        if seg_hi <= seg_lo:
            continue
        delta = (Fraction(camera_row["pos"]) - zero) - phys
        matched = None
        for idx, (island_delta, _spans) in enumerate(islands):
            if abs(island_delta - delta) <= Fraction(1, SR):
                matched = idx
                break
        if matched is None:
            islands.append((delta, [(seg_lo, seg_hi)]))
        else:
            islands[matched][1].append((seg_lo, seg_hi))

    projected: list[tuple[Fraction, Fraction, Fraction]] = []
    for delta, spans in islands:
        spans.sort(key=lambda pair: pair[0])
        merged: list[list[Fraction]] = []
        for lo, hi in spans:
            if not merged or lo > merged[-1][1] + Fraction(1, 2):
                merged.append([lo, hi])
            else:
                merged[-1][1] = max(merged[-1][1], hi)
        for lo, hi in merged:
            projected.append((lo, hi, delta))
    projected.sort(key=lambda item: item[0])
    return projected


def _parse_wav_clock_hint(row: dict) -> tuple[str, float | None]:
    """Extract ``(YYYY-MM-DD date or "", time_of_day_seconds or None)`` from clock_hint."""
    hint = row.get("clock_hint")
    if not isinstance(hint, dict):
        return "", None
    date_str = str(hint.get("date") or "").strip()
    if not date_str:
        fdate = str(hint.get("filename_date") or "").strip()
        if len(fdate) == 8 and fdate.isdigit():
            date_str = f"{fdate[:4]}-{fdate[4:6]}-{fdate[6:8]}"
    tod_s: float | None = None
    for key in ("creation_time", "filename_time"):
        raw_t = str(hint.get(key) or "").strip()
        if not raw_t:
            continue
        m = re.match(r"^(\d{2}):?(\d{2}):?(\d{2})(?:\.(\d+))?$", raw_t)
        if m:
            hh, mm, ss = int(m.group(1)), int(m.group(2)), int(m.group(3))
            if 0 <= hh < 24 and 0 <= mm < 60 and 0 <= ss < 60:
                tod_s = float(hh * 3600 + mm * 60 + ss)
                break
    if tod_s is None:
        tref = hint.get("time_reference")
        sr = int(row.get("sample_rate") or 0)
        if isinstance(tref, (int, float)) and tref > 0 and sr > 0:
            tod_s = float(tref) / float(sr)
            if tod_s >= 86400.0:
                tod_s = tod_s % 86400.0
    return date_str, tod_s


def _day_calendar_dates(raw: dict[str, dict[str, str]]) -> set[str]:
    """Collect local calendar dates observed in a shoot day's video metadata/filenames."""
    from collections import Counter

    counts: Counter[str] = Counter()
    for row in raw.values():
        creation = str(row.get("creation") or "").strip()
        if len(creation) >= 10 and creation[4] == "-" and creation[7] == "-":
            try:
                if creation.endswith("Z") or creation.endswith("+00:00"):
                    dt = datetime.fromisoformat(creation.replace("Z", "+00:00"))
                    counts[(dt + timedelta(hours=8)).strftime("%Y-%m-%d")] += 1
                else:
                    counts[creation[:10]] += 1
            except ValueError:
                counts[creation[:10]] += 1
        fname = str(row.get("file") or "")
        m = re.search(r"_(\d{2})(\d{2})(\d{2})", fname)
        if m:
            counts[f"20{m.group(1)}-{m.group(2)}-{m.group(3)}"] += 1
    if not counts:
        return set()
    # Filter out single-clip stray clock artifacts (<2% of clips) while keeping main shoot day + overnight tail
    total = sum(counts.values())
    main_dates = {d for d, c in counts.items() if c >= max(1, int(total * 0.02))}
    return main_dates or {counts.most_common(1)[0][0]}


def _day_primary_date(raw: dict[str, dict[str, str]]) -> str:
    """Return the modal (primary daytime) local YYYY-MM-DD date for a shoot day."""
    from collections import Counter

    counts: Counter[str] = Counter()
    for row in raw.values():
        creation = str(row.get("creation") or "").strip()
        if len(creation) >= 10 and creation[4] == "-" and creation[7] == "-":
            try:
                if creation.endswith("Z") or creation.endswith("+00:00"):
                    dt = datetime.fromisoformat(creation.replace("Z", "+00:00"))
                    counts[(dt + timedelta(hours=8)).strftime("%Y-%m-%d")] += 1
                else:
                    counts[creation[:10]] += 1
            except ValueError:
                counts[creation[:10]] += 1
        fname = str(row.get("file") or "")
        m = re.search(r"_(\d{2})(\d{2})(\d{2})", fname)
        if m:
            counts[f"20{m.group(1)}-{m.group(2)}-{m.group(3)}"] += 1
    return counts.most_common(1)[0][0] if counts else ""


def _timecode_prior_candidates(
    wav_date: str,
    wav_tod_s: float,
    wav_dur_s: float,
    day_layouts: list[dict],
    refs_by_day: dict[str, list[dict]],
    *,
    margin_s: float = 180.0,
) -> list[tuple[int, float, list[dict]]]:
    """Build ordered ``(priority, prior_virtual_start_s, overlapping_clips)`` windows."""
    from .recording_rigid_rod import assign_wav_to_day_clock_detailed

    candidates: list[tuple[int, float, list[dict]]] = []
    # Prefer exact day+clock mapping (including wrapped 24h overnight handling) first
    preferred = assign_wav_to_day_clock_detailed(wav_date, wav_tod_s, wav_dur_s, day_layouts, margin_s=max(margin_s, 1800.0))
    seen_priors: set[tuple[str, int]] = set()
    if preferred is not None:
        pref_day, pref_clock, _pref_chrono = preferred
        layout = next((item for item in day_layouts if str(item["day"]) == pref_day), None)
        day_refs = refs_by_day.get(pref_day) or []
        if layout is not None and day_refs:
            p0 = float(layout["physical_zero"])
            v0 = float(layout["virtual_start_s"])
            prior_v = v0 + (pref_clock - p0)
            nearby = [
                r for r in day_refs
                if r["virtual_end_s"] >= prior_v - margin_s and r["virtual_start_s"] <= prior_v + wav_dur_s + margin_s
            ]
            if nearby:
                candidates.append((0, prior_v, nearby))
                seen_priors.add((pref_day, round(prior_v)))

    for layout in day_layouts:
        day_key = str(layout["day"])
        day_refs = refs_by_day.get(day_key) or []
        if not day_refs:
            continue
        p0 = float(layout["physical_zero"])
        p_end = p0 + float(layout["physical_end"])
        v0 = float(layout["virtual_start_s"])
        day_dates = layout.get("calendar_dates") or set()
        date_matches = bool(wav_date and wav_date in day_dates)
        # Test same-day time-of-day AND overnight +24h wrap (00:00–06:00)
        for wrap_offset in (0.0, 86400.0):
            cand_pos = wav_tod_s + wrap_offset
            if cand_pos + wav_dur_s + margin_s < p0 or cand_pos - margin_s > p_end:
                continue
            prior_v = v0 + (cand_pos - p0)
            key = (day_key, round(prior_v))
            if key in seen_priors:
                continue
            lo_v = prior_v - margin_s
            hi_v = prior_v + wav_dur_s + margin_s
            nearby = [
                r for r in day_refs
                if r["virtual_end_s"] >= lo_v and r["virtual_start_s"] <= hi_v
            ]
            if not nearby:
                continue
            priority = 1 + (0 if date_matches else 2) + (0 if wrap_offset == 0.0 else 1)
            candidates.append((priority, prior_v, nearby))
            seen_priors.add(key)
    candidates.sort(key=lambda item: (item[0], -len(item[2])))
    return candidates


def _solve_short_recording_candidates(
    original: np.ndarray,
    candidate_refs: list[WaveformReference],
    reference_rows: list[dict],
    day_layouts: list[dict],
    sample_rate: int,
) -> dict:
    """Resolve a 4–20s WAV across multi-day/multi-window candidate references.

    ``solve_recording_waveform`` requires 2–4 unique-camera references that each
    cover the full short recording. We group fingerprint hits by day and build
    one merged reference excerpt per camera (bounded to 180s) from the cached
    16kHz audio, accepting a placement only when exactly one day aligns cleanly.
    """
    max_ref_samples = 180 * sample_rate
    by_day_cam: dict[str, dict[str, list[WaveformReference]]] = {}
    for ref in candidate_refs:
        ref_sec = Fraction(ref.timeline_start_samples, sample_rate)
        day_key = None
        for layout in day_layouts:
            if layout["virtual_start_s"] - 1 <= ref_sec <= layout["virtual_end_s"] + 1:
                day_key = str(layout["day"])
                break
        if day_key is None:
            continue
        by_day_cam.setdefault(day_key, {}).setdefault(ref.camera.strip().casefold(), []).append(ref)

    aligned_results: list[dict] = []
    last_failure: dict = {"status": "unresolved", "reason": "insufficient_or_excess_references"}
    for day_key, cam_map in by_day_cam.items():
        if len(cam_map) < 2:
            continue
        cluster_refs: list[WaveformReference] = []
        for canonical_cam, refs in sorted(cam_map.items())[:4]:
            span_start = min(r.timeline_start_samples for r in refs)
            span_end = max(r.timeline_start_samples + r.samples.size for r in refs)
            best_row = None
            best_overlap = -1
            for rrow in reference_rows:
                if rrow["camera"].strip().casefold() != canonical_cam:
                    continue
                r_origin = rrow["timeline_start_samples"]
                r_size = rrow["cache_path"].stat().st_size // 4
                overlap = min(r_origin + r_size, span_end) - max(r_origin, span_start)
                if overlap > best_overlap:
                    best_overlap = overlap
                    best_row = (rrow, r_origin, r_size)
            if best_row is None or best_overlap <= 0:
                continue
            rrow, r_origin, r_size = best_row
            lo = max(0, span_start - r_origin - 2 * sample_rate)
            hi = min(r_size, span_end - r_origin + 2 * sample_rate)
            if hi - lo > max_ref_samples:
                mid = (lo + hi) // 2
                lo = max(0, mid - max_ref_samples // 2)
                hi = min(r_size, lo + max_ref_samples)
            if hi - lo < original.size:
                continue
            source = np.memmap(rrow["cache_path"], mode="r", dtype="<f4")
            excerpt = normalize_waveform_samples(np.array(source[lo:hi], copy=True))
            del source
            cluster_refs.append(WaveformReference(rrow["camera"].strip(), r_origin + lo, excerpt))
        if not 2 <= len(cluster_refs) <= 4:
            continue
        res = solve_recording_waveform(original, cluster_refs, sample_rate)
        if res["status"] == "aligned":
            aligned_results.append(res)
        else:
            last_failure = res

    if len(aligned_results) == 1:
        return aligned_results[0]
    if len(aligned_results) > 1:
        return {"status": "unresolved", "reason": "ambiguous_multiday_waveform", "method": "waveform_alignment"}
    return last_failure


def _pack_recording_tracks(placements: list[dict], *, max_seam_frames: int = 4) -> list[dict]:
    """Pack non-overlapping WAV placements onto device-named tracks (e.g. TX01–TX04).

    Recordings sharing a physical recorder/transmitter device stay on that
    device's dedicated track (splitting to ``<device>_2`` only if two files from
    the same device physically overlap). Unnamed recordings fall back to compact
    numbered tracks ``原录音_1``, ``原录音_2``, …
    """
    ordered = sorted(placements, key=lambda item: (str(item.get("_device") or ""), item["at"], item["frames"], item["media_id"], item["source"]))
    device_lanes: dict[str, list[int]] = {}
    unnamed_lanes: list[int] = []
    for entry in ordered:
        device = str(entry.pop("_device", "") or "").strip()
        if device:
            lanes = device_lanes.setdefault(device, [])
            chosen: int | None = None
            for idx, end_frame in enumerate(lanes):
                if entry["at"] >= end_frame:
                    lanes[idx] = entry["at"] + entry["frames"]
                    chosen = idx + 1
                    break
                # Absorb small quantization overlap at back-to-back auto-split boundaries (e.g. DJI 30m splits)
                overlap = end_frame - entry["at"]
                if 0 < overlap <= max_seam_frames and entry["frames"] > overlap + 1:
                    entry["at"] += overlap
                    entry["source"] += overlap
                    entry["frames"] -= overlap
                    lanes[idx] = entry["at"] + entry["frames"]
                    chosen = idx + 1
                    break
            if chosen is None:
                lanes.append(entry["at"] + entry["frames"])
                chosen = len(lanes)
            entry["track"] = device if chosen == 1 else f"{device}_{chosen}"
        else:
            chosen = None
            for idx, end_frame in enumerate(unnamed_lanes):
                if entry["at"] >= end_frame:
                    unnamed_lanes[idx] = entry["at"] + entry["frames"]
                    chosen = idx + 1
                    break
            if chosen is None:
                unnamed_lanes.append(entry["at"] + entry["frames"])
                chosen = len(unnamed_lanes)
            entry["track"] = f"原录音_{chosen}"
    ordered.sort(key=lambda item: (item["track"], item["at"], item["frames"], item["media_id"], item["source"]))
    return ordered


def auto_align_recordings(
    *,
    inventory,
    local_paths,
    work: Path,
    media_base: Path,
    days,
    master: Path,
    roots,
    context,
    prior,
    check_cancelled,
    log=lambda text: None,
    budget_seconds: float | None = None,
    allow_replace_automatic: bool = False,
):
    budget_start = monotonic()

    def over_budget() -> bool:
        return budget_seconds is not None and (monotonic() - budget_start) > budget_seconds

    def pending(reason):
        return None, [
            {
                "code": reason,
                "message": "独立录音未自动确认：" + reason + "；保留既有摆位，不以机内参考声冒充完整录音交付。",
            }
        ]

    if prior and (not isinstance(prior, dict) or prior.get("confirmation_source") != "automatic_waveform.v1"):
        return pending("existing_recording_authority_preserved")
    if not inventory["candidates"]:
        return pending("recording_roster_unknown")
    if not context or not all(context):
        return pending("missing_sync_revision_context")
    if not days:
        return pending("missing_sync_days")

    timebase = fcpxml_project_timebase(master)
    if timebase["status"] != "confirmed":
        return pending("unverified_master_timebase")
    rate = Fraction(timebase["numerator"], timebase["denominator"])

    from .media_identity import _atomic_json
    from .recording_reference_index import build_recording_reference_candidates

    clocks_path = work / "recording_reference_clocks.json"
    clocks = json.loads(clocks_path.read_text()) if clocks_path.exists() else {}

    reference_rows = []
    day_layouts = []
    seen = set()
    master_offset_frames = 0
    virtual_offset_s = Fraction(0)

    pending_ref_entries: list[dict] = []
    missing_clock_paths: list[tuple[str, Path]] = []
    for day in days:
        rows = _read_position_table(work / f"positions_{day}_compressed.tsv")
        raw = {r["id"]: r for r in _read_position_table(work / f"positions_{day}.tsv")}
        if not rows or len(rows) != len(raw):
            return pending("ambiguous_master_coordinates")
        zero = min(Fraction(r["pos"]) for r in rows)
        physical_zero = min(Fraction(r["pos"]) for r in raw.values())
        physical_end = max(Fraction(r["pos"]) - physical_zero + Fraction(r["dur"]) for r in raw.values())
        compressed_span = max(Fraction(r["pos"]) + Fraction(r["dur"]) for r in rows) - zero
        day_master_frames = round(compressed_span * rate)

        for row in rows:
            check_cancelled()
            if over_budget():
                _atomic_json(clocks_path, clocks)
                return pending("reference_probe_budget_incomplete")
            if row["cam"] == "?":
                continue
            path = (media_base / row["dir"] / row["file"]).resolve(strict=True)
            if not any(path.is_relative_to(Path(root).resolve()) for root in roots):
                return pending("reference_outside_media_roots")
            identity = media_id_for_path(path)
            if not identity or identity in seen:
                return pending("duplicate_or_unverified_reference_media")
            seen.add(identity)
            occurrence = "\0".join((str(day), row["cam"], str(Path(row["dir"]) / row["file"]), identity))
            expected_id = "v2_" + hashlib.sha1(occurrence.encode("utf-8")).hexdigest()[:32]
            if row["id"] != expected_id:
                return pending("reference_cache_identity_changed")
            cache = work / "audio" / (row["id"] + ".f32")
            if not cache.is_file() and work.name == "work" and work.parent.name == ".multicam-sync":
                from .multicam_sync_engine import resolve_sync_audio_dir
                cache = resolve_sync_audio_dir(work.parent.parent) / (row["id"] + ".f32")
            if not cache.is_file() or cache.stat().st_size < 4 * SR * 4:
                continue
            if identity not in clocks:
                missing_clock_paths.append((identity, path))
            pending_ref_entries.append(
                dict(
                    media_id=identity,
                    day=str(day),
                    camera=row["cam"],
                    cache_path=cache,
                    duration_s=float(Fraction(row["dur"])),
                    base_seconds=virtual_offset_s + Fraction(raw[row["id"]]["pos"]) - physical_zero,
                )
            )

        from .recording_rigid_rod import detect_wrapped_midnight_layout

        day_layouts.append(
            {
                "day": day,
                "rows": rows,
                "raw": raw,
                "zero": zero,
                "physical_zero": physical_zero,
                "physical_end": physical_end,
                "master_offset_frames": master_offset_frames,
                "master_span_frames": day_master_frames,
                "virtual_start_s": virtual_offset_s,
                "virtual_end_s": virtual_offset_s + physical_end,
                "calendar_dates": _day_calendar_dates(raw),
                "primary_date": _day_primary_date(raw),
                "wrapped_midnight": detect_wrapped_midnight_layout(raw),
            }
        )
        master_offset_frames += day_master_frames
        virtual_offset_s += physical_end + _DAY_GUARD_SECONDS

    if missing_clock_paths:
        total_probes = len(missing_clock_paths)
        log(f"正在校验参考视频音轨时钟 0/{total_probes}…")
        probed = 0
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {
                pool.submit(_audio_start, path, check_cancelled): identity
                for identity, path in missing_clock_paths
            }
            for future in as_completed(futures):
                check_cancelled()
                if over_budget():
                    for pending_future in futures:
                        pending_future.cancel()
                    _atomic_json(clocks_path, clocks)
                    return pending("reference_probe_budget_incomplete")
                identity = futures[future]
                offset = future.result()
                clocks[identity] = [offset.numerator, offset.denominator]
                probed += 1
                if probed % 100 == 0 or probed == total_probes:
                    log(f"正在校验参考视频音轨时钟 {probed}/{total_probes}…")
                if probed % 400 == 0:
                    _atomic_json(clocks_path, clocks)

    refs_by_day: dict[str, list[dict]] = {}
    for entry in pending_ref_entries:
        identity = entry["media_id"]
        start_s = float(entry["base_seconds"] + Fraction(*clocks[identity]))
        start = (entry["base_seconds"] + Fraction(*clocks[identity])) * SR
        ref_row = dict(
            media_id=identity,
            day=entry["day"],
            camera=entry["camera"],
            cache_path=entry["cache_path"],
            duration_s=entry["duration_s"],
            virtual_start_s=start_s,
            virtual_end_s=start_s + entry["duration_s"],
            timeline_start_samples=round(start),
        )
        reference_rows.append(ref_row)
        refs_by_day.setdefault(entry["day"], []).append(ref_row)

    _atomic_json(clocks_path, clocks)
    if len({r["camera"] for r in reference_rows}) < 2:
        return pending("insufficient_independent_references")

    total_master_frames = master_offset_frames
    placements, evidence, unresolved = [], [], []
    total_candidates = len(inventory["candidates"])
    feature_memory_cache: dict[str, np.ndarray] = {}
    cache_lock = Lock()
    use_timecode_fast_path = len(reference_rows) > 32
    fast_index_holder: dict[str, Any] = {"index": None}
    fast_index_lock = Lock()

    def _decode_full_8k(audio_path: Path) -> np.ndarray:
        try:
            data = _process(
                [
                    "ffmpeg", "-nostdin", "-v", "error", "-i", str(audio_path), "-map", "0:a:0",
                    "-ac", "1", "-ar", "8000", "-f", "f32le", "pipe:1",
                ],
                check_cancelled,
            )
            return _normalized(np.frombuffer(data, dtype="<f4"))
        except ValueError:
            return np.empty(0, dtype=np.float32)

    def _decode_slice_8k(audio_path: Path, ss_s: float, dur_s: float) -> np.ndarray:
        try:
            data = _process(
                [
                    "ffmpeg", "-nostdin", "-v", "error", "-ss", f"{max(0.0, ss_s):.3f}",
                    "-i", str(audio_path), "-map", "0:a:0", "-t", f"{max(4.0, dur_s):.3f}",
                    "-ac", "1", "-ar", "8000", "-f", "f32le", "pipe:1",
                ],
                check_cancelled,
            )
            return _normalized(np.frombuffer(data, dtype="<f4"))
        except ValueError:
            return np.empty(0, dtype=np.float32)

    def _has_active_camera_overlap(layout: dict, phys_lo_s: float, phys_hi_s: float) -> bool:
        lo_f = max(Fraction(0), Fraction(int(round(phys_lo_s * 1000)), 1000))
        hi_f = min(layout["physical_end"], Fraction(int(round(phys_hi_s * 1000)), 1000))
        if hi_f <= lo_f:
            return False
        spans = _compressed_active_spans(
            rows=layout["rows"],
            raw=layout["raw"],
            zero=layout["zero"],
            physical_zero=layout["physical_zero"],
            physical_start=lo_f,
            physical_end=hi_f,
        )
        return any((s_hi - s_lo) >= Fraction(1) for s_lo, s_hi, _ in spans)

    def _get_fast_index():
        if fast_index_holder["index"] is None:
            with fast_index_lock:
                if fast_index_holder["index"] is None:
                    from .recording_reference_index import FastFingerprintIndex
                    from .multicam_sync_engine import resolve_recording_fingerprints_dir
                    fp_dir = (
                        resolve_recording_fingerprints_dir(work.parent.parent, for_write=True)
                        if work.name == "work" and work.parent.name == ".multicam-sync"
                        else work / "recording-fingerprints"
                    )
                    log("正在装载全库声纹矩阵索引（单次内存加速）…")
                    fast_index_holder["index"] = FastFingerprintIndex(
                        reference_rows,
                        fp_dir,
                        check_cancelled=check_cancelled,
                    )
        return fast_index_holder["index"]

    # Stage A (Primary real-shoot engine): Device Rigid-Rod model (same physics as sync.py)
    rod_resolved: dict[str, dict] = {}
    device_by_id: dict[str, str] = {}
    if use_timecode_fast_path and total_candidates >= 2:
        from .recording_rigid_rod import align_device_rods

        rod_resolved, device_by_id = align_device_rods(
            candidates=inventory["candidates"],
            local_paths=local_paths,
            day_layouts=day_layouts,
            refs_by_day=refs_by_day,
            parse_clock_hint=_parse_wav_clock_hint,
            decode_full_8k=_decode_full_8k,
            decode_slice_8k=_decode_slice_8k,
            has_active_camera_overlap=_has_active_camera_overlap,
            sample_rate_16k=SR,
            check_cancelled=check_cancelled,
            log=log,
            max_workers=6,
        )

    def _align_one_candidate(row: dict) -> tuple[str, list[dict], dict]:
        """Align one candidate WAV; returns (identity, new_placements, evidence_row)."""
        check_cancelled()
        identity = row["media_id"]
        path = local_paths.get(identity)
        name = path.name if path else str(row.get("name") or "")
        sample_count = int(row.get("sample_count", 0) or 0)
        sample_rate = int(row.get("sample_rate", 0) or 0)
        duration_s = Fraction(sample_count, sample_rate) if sample_rate > 0 else Fraction(0)
        channels = int(row.get("channels", 0) or 0)
        device_label = device_by_id.get(identity, "")
        row_status = str(row.get("status") or "")
        if row_status == "invalid_or_empty_audio" or (row_status == "unverified_candidate" and sample_count <= 0):
            return (
                identity,
                [],
                {
                    "media_id": identity,
                    "name": name,
                    "device": device_label,
                    "status": "unresolved",
                    "reason": "empty_audio_file",
                },
            )
        if row_status == "unsupported_or_unreadable_audio":
            return (
                identity,
                [],
                {
                    "media_id": identity,
                    "name": name,
                    "device": device_label,
                    "status": "unresolved",
                    "reason": "unsupported_or_unreadable_audio",
                },
            )
        if over_budget():
            return (
                identity,
                [],
                {
                    "media_id": identity,
                    "name": name,
                    "device": device_label,
                    "status": "unresolved",
                    "reason": "budget_incomplete",
                },
            )
        if (
            row_status != "unverified_candidate"
            or not path
            or not 1 <= channels <= _MAX_WAV_CHANNELS
            or not 4 <= duration_s <= 4 * 3600
        ):
            return (
                identity,
                [],
                {
                    "media_id": identity,
                    "name": name,
                    "device": device_label,
                    "status": "unresolved",
                    "reason": "duration_channel_or_budget_unsupported",
                },
            )

        measurement_count = int(duration_s * SR)
        result: dict | None = rod_resolved.get(identity)

        # Stage B (Stray / uncalibrated real-shoot fallback): Timecode narrow window -> 12ms BLAS matrix GCC-PHAT
        if result is None and use_timecode_fast_path:
            wav_8k = _decode_full_8k(path)
            if wav_8k.size >= 4 * 8000:
                wav_date, wav_tod_s = _parse_wav_clock_hint(row)
                if wav_tod_s is not None:
                    priors = _timecode_prior_candidates(
                        wav_date, wav_tod_s, float(duration_s), day_layouts, refs_by_day, margin_s=180.0
                    )
                    for _prio, prior_v, nearby_clips in priors:
                        tc_res = solve_timecode_guided_gcc_phat(
                            wav_8k,
                            measurement_count,
                            nearby_clips,
                            prior_virtual_start_s=prior_v,
                            sample_rate_16k=SR,
                            check_cancelled=check_cancelled,
                        )
                        if tc_res["status"] == "aligned":
                            tc_res["timecode_guided"] = True
                            result = tc_res
                            break

                # Single-pass BLAS matrix fallback (~12ms) reusing in-memory wav_8k (zero extra ffmpeg / zero 45s solve_long_recording!)
                if result is None:
                    win_sec = 8 if float(duration_s) >= 40.0 else 4
                    win_8k = win_sec * 8000
                    n_wins = 7 if float(duration_s) >= 120.0 else 5
                    if wav_8k.size >= win_8k:
                        starts_8k = [
                            int(i * (wav_8k.size - win_8k) // max(1, n_wins - 1))
                            for i in range(n_wins)
                        ]
                        starts_8k = sorted(set(starts_8k))
                        blas_windows_8k = [(s, wav_8k[s : s + win_8k]) for s in starts_8k]
                        fidx = _get_fast_index()
                        cands = fidx.query_windows(blas_windows_8k, sample_rate=8000, check_cancelled=check_cancelled)
                        if cands.complete and cands.references:
                            # Scale 8kHz candidate window starts to 16kHz coordinate grid for solve_continuous_roll_gcc_phat
                            refs_16k = [
                                WaveformReference(
                                    r.camera,
                                    r.timeline_start_samples * 2,
                                    np.repeat(r.samples, 2),
                                )
                                for r in cands.references
                            ]
                            per_win_16k = tuple(
                                tuple(
                                    WaveformReference(
                                        r.camera,
                                        r.timeline_start_samples * 2,
                                        np.repeat(r.samples, 2),
                                    )
                                    for r in group
                                )
                                for group in cands.per_window_references
                            )
                            wins_16k = [(s * 2, np.repeat(w, 2)) for s, w in blas_windows_8k]
                            result = solve_continuous_roll_gcc_phat(
                                wins_16k,
                                measurement_count,
                                refs_16k,
                                SR,
                                check_cancelled=check_cancelled,
                                per_window_references=per_win_16k,
                            )
                        else:
                            result = {"status": "unresolved", "reason": cands.reason or "weak_or_ambiguous_waveform"}
                    else:
                        result = {"status": "unresolved", "reason": "original_window_boundary_unverified"}
            else:
                result = {"status": "unresolved", "reason": "original_window_boundary_unverified"}

        # Stage C (Synthetic deterministic test path when reference_rows <= 32):
        if result is None:
            window_seconds = 8 if duration_s >= 40 else 4
            starts = [i * (measurement_count - window_seconds * SR) // 4 for i in range(5)]
            last_measured: dict = {"windows": [], "refs": [], "per_window": None}

            def _build_cands(win_list):
                from .multicam_sync_engine import resolve_recording_fingerprints_dir
                fp_dir = (
                    resolve_recording_fingerprints_dir(work.parent.parent, for_write=True)
                    if work.name == "work" and work.parent.name == ".multicam-sync"
                    else work / "recording-fingerprints"
                )
                return build_recording_reference_candidates(
                    reference_rows, win_list, fp_dir,
                    sample_rate=SR, check_cancelled=check_cancelled,
                    memory_cache=feature_memory_cache,
                    memory_cache_lock=cache_lock,
                )

            def measure(window_starts):
                if duration_s < 20:
                    data = _process(
                        [
                            "ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0",
                            "-t", str(float(duration_s)), "-ac", "1", "-ar", str(SR), "-f", "f32le", "pipe:1",
                        ],
                        check_cancelled,
                    )
                    original = _normalized(np.frombuffer(data, dtype="<f4"))
                    if original.size < 4 * SR:
                        return {"status": "unresolved", "reason": "original_window_boundary_unverified"}
                    short_starts = [0, max(0, (original.size - 4 * SR) // 2), max(0, original.size - 4 * SR)]
                    windows = [(start, original[start : start + 4 * SR]) for start in sorted(set(short_starts))]
                    candidates = _build_cands(windows)
                    if not candidates.complete:
                        return {"status": "unresolved", "reason": candidates.reason}
                    last_measured["windows"] = windows
                    last_measured["refs"] = candidates.references
                    last_measured["per_window"] = candidates.per_window_references
                    last_measured["count"] = original.size
                    res = _solve_short_recording_candidates(
                        original, candidates.references, reference_rows, day_layouts, SR
                    )
                    res["candidate_search"] = candidates.metadata
                    return res
                windows = []
                for source_start in window_starts:
                    check_cancelled()
                    if over_budget():
                        return {"status": "unresolved", "reason": "budget_incomplete"}
                    data = _process(
                        [
                            "ffmpeg", "-nostdin", "-v", "error", "-ss", str(float(Fraction(source_start, SR))),
                            "-i", str(path), "-map", "0:a:0", "-t", str(window_seconds),
                            "-ac", "1", "-ar", str(SR), "-f", "f32le", "pipe:1",
                        ],
                        check_cancelled,
                    )
                    samples = _normalized(np.frombuffer(data, dtype="<f4"))
                    if len(samples) != window_seconds * SR:
                        return {"status": "unresolved", "reason": "original_window_boundary_unverified"}
                    windows.append((source_start, samples))
                if media_id_for_path(path) != identity:
                    return {"status": "unresolved", "reason": "original_identity_changed"}
                candidates = _build_cands(windows)
                if not candidates.complete:
                    return {"status": "unresolved", "reason": candidates.reason}
                last_measured["windows"] = windows
                last_measured["refs"] = candidates.references
                last_measured["per_window"] = candidates.per_window_references
                last_measured["count"] = measurement_count
                res = solve_long_recording(
                    windows, measurement_count, candidates.references, SR, check_cancelled=check_cancelled
                )
                res["candidate_search"] = candidates.metadata
                return res

            result = measure(starts)
            if result.get("reason") == "insufficient_anchor_corroboration" and duration_s >= 45:
                shifted = [start + (SR if 0 < i < 4 else 0) for i, start in enumerate(starts)]
                result = measure(shifted)
                result["anchor_retry"] = "interior_plus_1_second"
            if result["status"] != "aligned" and last_measured["windows"]:
                gcc_res = solve_continuous_roll_gcc_phat(
                    last_measured["windows"][:9],
                    int(last_measured.get("count") or measurement_count),
                    last_measured["refs"],
                    SR,
                    check_cancelled=check_cancelled,
                    per_window_references=last_measured["per_window"],
                )
                if gcc_res["status"] == "aligned":
                    result = gcc_res

        if result["status"] != "aligned":
            unresolved_ev: dict = {
                "media_id": identity,
                "name": name,
                "device": device_label,
                "status": "unresolved",
                "reason": result["reason"],
            }
            if result.get("day"):
                unresolved_ev["day"] = result["day"]
            if result.get("alignment_basis"):
                unresolved_ev["alignment_basis"] = result["alignment_basis"]
            if result.get("split_chain_source_media_id"):
                unresolved_ev["split_chain_source_media_id"] = result["split_chain_source_media_id"]
            return identity, [], unresolved_ev

        virtual_start = Fraction(*result["timeline_start_seconds"])
        is_continuous_roll = result.get("scope") == "continuous_roll_gcc_phat"
        matched_layout = next(
            (
                item
                for item in day_layouts
                if (
                    item["virtual_start_s"] - duration_s <= virtual_start < item["virtual_end_s"]
                    if is_continuous_roll
                    else item["virtual_start_s"] - Fraction(1, 2) <= virtual_start < item["virtual_end_s"]
                )
            ),
            None,
        )
        if matched_layout is None:
            return identity, [], {"media_id": identity, "status": "unresolved", "reason": "original_range_outside_master"}

        physical_start = virtual_start - matched_layout["virtual_start_s"]
        if not is_continuous_roll and (
            physical_start < -Fraction(1, 2) or physical_start + duration_s > matched_layout["physical_end"] + Fraction(1, 2)
        ):
            return identity, [], {"media_id": identity, "status": "unresolved", "reason": "original_range_outside_master"}
        clamped_start = max(Fraction(0), physical_start)
        clamped_end = min(physical_start + duration_s, matched_layout["physical_end"])
        if clamped_end <= clamped_start:
            return identity, [], {"media_id": identity, "status": "unresolved", "reason": "original_range_outside_master"}

        day_base_frame = matched_layout["master_offset_frames"]
        day_end_frame = day_base_frame + matched_layout["master_span_frames"]
        total_wav_frames_exact = Fraction(row["sample_count"], row["sample_rate"]) * rate
        total_wav_frames = total_wav_frames_exact.numerator // total_wav_frames_exact.denominator

        if is_continuous_roll:
            spans = _compressed_active_spans(
                rows=matched_layout["rows"],
                raw=matched_layout["raw"],
                zero=matched_layout["zero"],
                physical_zero=matched_layout["physical_zero"],
                physical_start=clamped_start,
                physical_end=clamped_end,
            )
            # Per-island sub-250ms acoustic micro-refinement for multi-take continuous rolls
            # (eliminates Cam A per-take TC jitter ±20–60ms and 30-min recorder crystal drift)
            island_wav_8k: np.ndarray | None = None
            day_refs_for_island: list[dict] = []
            primary_cam_for_island = ""
            if len(spans) >= 2 and float(duration_s) >= 60.0 and path.is_file():
                day_refs_for_island = refs_by_day.get(str(matched_layout["day"])) or []
                if day_refs_for_island:
                    cams_sorted = sorted(
                        {str(r.get("camera") or "").strip().casefold() for r in day_refs_for_island if str(r.get("camera") or "").strip()}
                    )
                    primary_cam_for_island = cams_sorted[0] if cams_sorted else ""
                    island_wav_8k = _decode_full_8k(path)

            seg_placements: list[dict] = []
            for seg_lo, seg_hi, seg_delta in spans:
                eff_phys_start = physical_start
                if island_wav_8k is not None and island_wav_8k.size >= 4 * 8000:
                    refined_phys_s = _micro_refine_island_physical_start(
                        wav_8k=island_wav_8k,
                        physical_start_s=float(physical_start),
                        seg_lo_s=float(seg_lo),
                        seg_hi_s=float(seg_hi),
                        virtual_offset_s=float(matched_layout["virtual_start_s"]),
                        day_refs=day_refs_for_island,
                        primary_cam=primary_cam_for_island,
                        sample_rate_16k=SR,
                    )
                    eff_phys_start = Fraction(int(round(refined_phys_s * SR)), SR)
                at_exact = Fraction(day_base_frame) + (seg_lo + seg_delta) * rate
                at = max(day_base_frame, round(at_exact))
                # Compute source_frame directly at the rounded master frame `at` so
                # `at` and `source_frame` rounding errors never double-accumulate (±1 frame -> ±0.5 frame).
                phys_at_rounded = Fraction(at - day_base_frame, 1) / rate - seg_delta
                source_frame = max(0, round((phys_at_rounded - eff_phys_start) * rate))
                seg_frames_exact = (seg_hi - seg_lo) * rate
                frames = seg_frames_exact.numerator // seg_frames_exact.denominator
                frames = min(frames, total_wav_frames - source_frame, day_end_frame - at)
                if at < 0 or source_frame < 0 or frames < max(1, int(rate)) or at + frames > total_master_frames:
                    continue
                seg_placements.append(
                    dict(
                        media_id=identity,
                        name=path.name,
                        track="原录音_1",
                        _device=device_label,
                        at=at,
                        source=source_frame,
                        frames=frames,
                        source_kind="original",
                        timing_basis="original_unretimed",
                        source_rate_ratio=[1, 1],
                    )
                )
            if not seg_placements:
                return (
                    identity,
                    [],
                    {
                        "media_id": identity,
                        "name": name,
                        "day": matched_layout["day"],
                        "device": device_label,
                        "status": "unresolved",
                        "reason": "outside_active_camera_coverage",
                        "alignment_basis": result.get("alignment_basis") or "",
                    },
                )
            return (
                identity,
                seg_placements,
                dict(
                    media_id=identity,
                    name=name,
                    day=matched_layout["day"],
                    device=device_label,
                    segment_count=len(seg_placements),
                    waveform=result,
                ),
            )

        delta, gap_reason = _compressed_translation(
            rows=matched_layout["rows"],
            raw=matched_layout["raw"],
            zero=matched_layout["zero"],
            physical_zero=matched_layout["physical_zero"],
            physical_start=clamped_start,
            physical_end=clamped_end,
        )
        if delta is None:
            return identity, [], {"media_id": identity, "status": "unresolved", "reason": gap_reason}

        at_exact = Fraction(day_base_frame) + (clamped_start + delta) * rate
        at = max(day_base_frame, round(at_exact))
        frames = total_wav_frames
        if at + frames > day_end_frame:
            frames = day_end_frame - at
        if at < 0 or frames <= 0 or at + frames > total_master_frames:
            return identity, [], {"media_id": identity, "status": "unresolved", "reason": "zero_length_segment"}
        tail_samples = Fraction(row["sample_count"]) - Fraction(frames, 1) / rate * row["sample_rate"]
        return (
            identity,
            [
                dict(
                    media_id=identity,
                    name=path.name,
                    track="原录音_1",
                    at=at,
                    source=0,
                    frames=frames,
                    source_kind="original",
                    timing_basis="original_unretimed",
                    source_rate_ratio=[1, 1],
                )
            ],
            dict(
                media_id=identity,
                day=matched_layout["day"],
                reference_media_ids=[r["media_id"] for r in reference_rows],
                waveform=result,
                quantization_error_frames=[
                    (Fraction(at) - at_exact).numerator,
                    (Fraction(at) - at_exact).denominator,
                ],
                omitted_tail_samples=[max(0, tail_samples.numerator), tail_samples.denominator],
            ),
        )

    ordered_results: list[tuple[str, list[dict], dict] | None] = [None] * total_candidates
    if use_timecode_fast_path and total_candidates > 4:
        completed_count = 0
        aligned_file_count = 0
        aligned_seg_count = 0
        with ThreadPoolExecutor(max_workers=6) as pool:
            futures = {
                pool.submit(_align_one_candidate, row): idx
                for idx, row in enumerate(inventory["candidates"])
            }
            for future in as_completed(futures):
                check_cancelled()
                idx = futures[future]
                item = future.result()
                ordered_results[idx] = item
                completed_count += 1
                if item[1]:
                    aligned_file_count += 1
                    aligned_seg_count += len(item[1])
                if completed_count % 5 == 0 or completed_count == total_candidates:
                    log(f"原录音波形核对 {completed_count}/{total_candidates}（已对齐 {aligned_file_count} 条 / {aligned_seg_count} 段）")
    else:
        for idx, row in enumerate(inventory["candidates"]):
            check_cancelled()
            aligned_files = len({p["media_id"] for p in placements})
            log(f"原录音波形核对 {idx + 1}/{total_candidates}（已对齐 {aligned_files} 条 / {len(placements)} 段）")
            item = _align_one_candidate(row)
            ordered_results[idx] = item
            if item[1]:
                placements.extend(item[1])
            else:
                unresolved.append(item[0])
            evidence.append(item[2])

    if use_timecode_fast_path and total_candidates > 4:
        for item in ordered_results:
            if item is None:
                continue
            ident, segs, ev = item
            if segs:
                placements.extend(segs)
            else:
                unresolved.append(ident)
            evidence.append(ev)

    if not placements:
        reason = next(
            (r["reason"] for r in evidence if r.get("status") == "unresolved"),
            "no_unambiguous_bounded_waveform_match",
        )
        return pending(reason)
    if prior and not allow_replace_automatic:
        non_blocking_reasons = {
            "empty_audio_file",
            "unsupported_or_unreadable_audio",
            "outside_active_camera_coverage",
            "original_range_outside_master",
            "duration_channel_or_budget_unsupported",
        }
        blocking_unresolved = [
            ev.get("media_id")
            for ev in evidence
            if ev.get("status") == "unresolved" and ev.get("reason") not in non_blocking_reasons
        ]
        prior_placed_ids = {p["media_id"] for p in prior.get("placements", []) if isinstance(p, dict) and p.get("media_id")}
        new_placed_ids = {p["media_id"] for p in placements}
        ev_by_id = {ev.get("media_id"): ev for ev in evidence if isinstance(ev, dict) and ev.get("media_id")}
        dropped_without_reason = [
            mid for mid in (prior_placed_ids - new_placed_ids)
            if (ev_by_id.get(mid) or {}).get("reason") not in non_blocking_reasons
        ]
        if blocking_unresolved or dropped_without_reason:
            return pending("partial_result_existing_authority_preserved")

    placements = _pack_recording_tracks(
        placements,
        max_seam_frames=max(4, round(rate * Fraction(1, 4))),
    )
    workspace_id, project_id, task_id = context
    check_cancelled()
    verified_audio_paths = {
        p["media_id"]: local_paths[p["media_id"]]
        for p in placements
        if p.get("media_id") in local_paths
    }
    DeviceMediaStore().bind_verified_paths(
        workspace_id,
        project_id,
        verified_audio_paths,
        roots,
    )
    next_revision = (int(prior.get("revision", 0) or 0) + 1) if isinstance(prior, dict) else 1
    alignment = dict(
        status="confirmed",
        sync_task_id=task_id,
        revision=next_revision,
        confirmation_source="automatic_waveform.v1",
        method="waveform_alignment_not_lip_sync_verification",
        placements=placements,
        evidence=evidence,
        unresolved_media_ids=unresolved,
        coverage="partial" if unresolved else "discovered_candidates_only",
    )
    diagnostics = [
        {
            "code": "waveform_alignment_partial" if unresolved else "waveform_alignment_completed",
            "message": f"已自动波形对齐 {len(placements)} 段原 WAV，未解 {len(unresolved)} 条；已打包写入独立音轨。",
        }
    ]
    return alignment, diagnostics
