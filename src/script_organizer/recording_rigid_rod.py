"""Device Rigid-Rod audio alignment engine (same physical model as sync.py).

Every field recorder or wireless transmitter (e.g. TX01, TX02, TX03, TX04)
maintains its own continuous internal clock across a shoot day, just like a
camera (A–F) without video. Instead of blind-searching every WAV independently:

1. Group WAV recordings into per-(day, device) rigid rods.
2. Measure 10–14 evenly spaced anchor WAVs per rod via narrow-window 8kHz
   speech-band GCC-PHAT against the already-synced camera audio caches.
3. Fit the robust affine clock model ``delta(t) = a * t + b`` (Theil-Sen +
   weighted IRWLS, matching ``vendor/multicam-audio-sync/scripts/sync.py``).
4. For every WAV on a locked rod:
   - Skip clips purely inside deleted common pauses in <0.1ms (zero decode).
   - Refine clips overlapping cameras with a tiny 28s / ±2.5s 8kHz GCC-PHAT
     slice (~15ms total) for sub-millisecond accuracy.
   - Preserve quiet / ambient / room-tone / non-speaking takes via the locked
     rod clock equation (``rod_clock_propagated``) instead of dropping them.
"""
from __future__ import annotations

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from fractions import Fraction
from pathlib import Path
import re
from typing import Any, Callable

import numpy as np

from .recording_waveform_solver import _gcc_phat_match, solve_timecode_guided_gcc_phat

SR8 = 8000
_MAX_DRIFT_PPM = 200e-6  # ±200 ppm realistic crystal clock drift bound


def infer_recording_device(row: dict[str, Any], path: Path | None) -> str:
    """Infer a stable physical recorder/transmitter label (e.g. TX01, ZoomF8)."""
    name = path.name if path is not None else str(row.get("name") or "")
    stem = Path(name).stem
    # Common wireless lavalier & field recorder prefixes: TX01_..., RX02_..., CH1_..., REC01_...
    m = re.match(r"^([A-Za-z]{1,6}\d{1,3})(?:[_\-\s]|$)", stem)
    if m:
        token = m.group(1).upper()
        # Exclude pure date/year tokens like 20261112
        if not token.isdigit():
            return token
    m2 = re.match(r"^(ZOOM[A-Za-z0-9]*|MIXPRE\d*|SOUNDDEV\d*|DEITY\d*|RODE\d*|DJI\d*)(?:[_\-\s]|$)", stem, re.IGNORECASE)
    if m2:
        return m2.group(1).upper()
    hint = row.get("clock_hint")
    if isinstance(hint, dict):
        orig = str(hint.get("originator") or "").strip()
        if orig and 2 <= len(orig) <= 20 and re.fullmatch(r"[A-Za-z0-9_\-\s]+", orig):
            return re.sub(r"\s+", "_", orig).upper()
    return ""


def _parse_date_ymd(date_s: str) -> datetime | None:
    try:
        return datetime.strptime(date_s, "%Y-%m-%d")
    except ValueError:
        return None


def _day_base_date(layout: dict[str, Any]) -> str:
    primary = str(layout.get("primary_date") or "").strip()
    if primary and _parse_date_ymd(primary):
        return primary
    dates = sorted(str(d) for d in (layout.get("calendar_dates") or set()) if _parse_date_ymd(str(d)))
    return dates[0] if dates else ""


def detect_wrapped_midnight_layout(raw: dict[str, dict[str, str]] | list[dict[str, str]] | None) -> dict[str, float] | None:
    """Detect a 24-hour SMPTE-wrapped day table where overnight ``00:00–06:00`` wrapped to ``[0, 21600]``.

    Returns a dict with ``cutoff_s``, ``overnight_lo``, ``overnight_hi``, ``daytime_lo``,
    ``daytime_hi`` when the table wraps around midnight and has a clear >=2h off-set gap
    separating the overnight tail from daytime shooting; otherwise returns ``None``.
    """
    if not raw:
        return None
    rows = list(raw.values()) if isinstance(raw, dict) else list(raw)
    intervals: list[tuple[float, float]] = []
    for row in rows:
        try:
            pos = float(row["pos"])
            dur = max(0.0, float(row.get("dur", 0.0)))
        except (KeyError, TypeError, ValueError):
            continue
        intervals.append((pos, pos + dur))
    if len(intervals) < 2:
        return None

    min_pos = min(lo for lo, _ in intervals)
    max_end = max(hi for _, hi in intervals)
    # Already unwrapped past 24h (e.g. 08:15..28:45) -> not wrapped
    if max_end > 86400.0 + 600.0:
        return None
    has_early = any(lo < 6.0 * 3600.0 for lo, _ in intervals)
    has_late = any(lo >= 18.0 * 3600.0 for lo, _ in intervals)
    if not (has_early and has_late):
        return None

    intervals.sort(key=lambda pair: pair[0])
    merged: list[list[float]] = []
    for lo, hi in intervals:
        if not merged or lo > merged[-1][1]:
            merged.append([lo, hi])
        else:
            merged[-1][1] = max(merged[-1][1], hi)

    best_gap: tuple[float, float, float] | None = None
    for idx in range(len(merged) - 1):
        prev_end = merged[idx][1]
        next_start = merged[idx + 1][0]
        gap = next_start - prev_end
        if prev_end <= 7.5 * 3600.0 and next_start >= 6.0 * 3600.0 and gap >= 7200.0:
            if best_gap is None or gap > best_gap[0]:
                best_gap = (gap, prev_end, next_start)
    if best_gap is None:
        return None

    _gap, overnight_hi, daytime_lo = best_gap
    return {
        "cutoff_s": 0.5 * (overnight_hi + daytime_lo),
        "overnight_lo": min_pos,
        "overnight_hi": overnight_hi,
        "daytime_lo": daytime_lo,
        "daytime_hi": max_end,
    }


def _span_distance(lo: float, hi: float, span_lo: float, span_hi: float) -> float:
    if hi < span_lo:
        return span_lo - hi
    if lo > span_hi:
        return lo - span_hi
    return 0.0


def assign_wav_to_day_clock_detailed(
    wav_date: str,
    wav_tod_s: float,
    wav_dur_s: float,
    day_layouts: list[dict[str, Any]],
    *,
    margin_s: float = 1800.0,
) -> tuple[str, float, float] | None:
    """Map a WAV's ``(date, time_of_day_s)`` onto ``(day_key, phys_clock_s, chrono_clock_s)``.

    Handles both standard unwrapped multi-day timelines (where overnight shooting
    continues past 86400s) and legacy 24h-wrapped position tables (where overnight
    ``00:00–05:30`` clips sit at ``[0, 19800]`` while belonging to ``primary_date + 1``).
    Enforces strict calendar-date consistency when both dates are known so a next-day
    morning recording can never be misassigned to the previous shoot day.
    """
    best: tuple[int, float, str, float, float] | None = None
    wav_dt = _parse_date_ymd(wav_date) if wav_date else None
    for layout in day_layouts:
        day_key = str(layout["day"])
        p0 = float(layout["physical_zero"])
        p_end = p0 + float(layout["physical_end"])
        base_date_s = _day_base_date(layout)
        base_dt = _parse_date_ymd(base_date_s) if base_date_s else None
        day_dates = layout.get("calendar_dates") or set()
        wrap_info = layout.get("wrapped_midnight")
        if wrap_info is None and isinstance(layout.get("raw"), dict):
            wrap_info = detect_wrapped_midnight_layout(layout["raw"])

        if isinstance(wrap_info, dict):
            cutoff_s = float(wrap_info["cutoff_s"])
            ov_lo = float(wrap_info["overnight_lo"])
            ov_hi = float(wrap_info["overnight_hi"])
            day_lo = float(wrap_info["daytime_lo"])
            day_hi = float(wrap_info["daytime_hi"])

            # 1) Daytime span (primary_date) + midnight-straddling recordings (e.g. 23:51 -> 00:21)
            day_rank = 2
            day_date_ok = True
            if wav_dt is not None and base_dt is not None:
                if wav_dt == base_dt:
                    day_rank = 0
                else:
                    day_date_ok = False
            elif wav_date and wav_date in day_dates:
                day_rank = 1

            if day_date_ok:
                ov_day = max(0.0, min(wav_tod_s + wav_dur_s, day_hi) - max(wav_tod_s, day_lo))
                ov_cross = max(0.0, min(wav_tod_s + wav_dur_s, 86400.0 + ov_hi) - max(wav_tod_s, 86400.0 + ov_lo))
                if ov_cross > ov_day and ov_cross > 0.0 and wav_tod_s >= day_lo - margin_s:
                    # Crosses midnight into the wrapped overnight tail; shift physical start by -86400s
                    score = (day_rank, 0.0, day_key, wav_tod_s - 86400.0, wav_tod_s)
                    if best is None or (score[0], score[1]) < (best[0], best[1]):
                        best = score
                elif wav_tod_s + wav_dur_s >= day_lo - margin_s and wav_tod_s <= day_hi + margin_s:
                    dist = _span_distance(wav_tod_s, wav_tod_s + wav_dur_s, day_lo, day_hi)
                    score = (day_rank, dist, day_key, wav_tod_s, wav_tod_s)
                    if best is None or (score[0], score[1]) < (best[0], best[1]):
                        best = score

            # 2) Overnight tail span (primary_date + 1 day, wrapped to [ov_lo, ov_hi])
            ov_rank = 2
            ov_date_ok = True
            if wav_dt is not None and base_dt is not None:
                if wav_dt == base_dt + timedelta(days=1):
                    ov_rank = 0
                else:
                    ov_date_ok = False
            elif wav_date and wav_date in day_dates:
                ov_rank = 1

            if ov_date_ok and wav_tod_s < cutoff_s:
                if wav_tod_s + wav_dur_s >= ov_lo - margin_s and wav_tod_s <= ov_hi + margin_s:
                    dist = _span_distance(wav_tod_s, wav_tod_s + wav_dur_s, ov_lo, ov_hi)
                    score = (ov_rank, dist, day_key, wav_tod_s, wav_tod_s + 86400.0)
                    if best is None or (score[0], score[1]) < (best[0], best[1]):
                        best = score
            continue

        # Standard unwrapped day layout
        for wrap_offset in (0.0, 86400.0):
            cand_clock = wav_tod_s + wrap_offset
            date_rank = 2
            if wav_dt is not None and base_dt is not None:
                expected_dt = base_dt + timedelta(days=1 if wrap_offset > 0 else 0)
                if wav_dt == expected_dt:
                    date_rank = 0
                else:
                    continue
            elif wav_date and wav_date in day_dates:
                date_rank = 1

            if cand_clock + wav_dur_s < p0 - margin_s or cand_clock > p_end + margin_s:
                continue
            dist = _span_distance(cand_clock, cand_clock + wav_dur_s, p0, p_end)
            score = (date_rank, dist, day_key, cand_clock, cand_clock)
            if best is None or (score[0], score[1]) < (best[0], best[1]):
                best = score
    if best is None:
        return None
    return best[2], best[3], best[4]


def assign_wav_to_day_clock(
    wav_date: str,
    wav_tod_s: float,
    wav_dur_s: float,
    day_layouts: list[dict[str, Any]],
    *,
    margin_s: float = 1800.0,
) -> tuple[str, float] | None:
    """Map a WAV's ``(date, time_of_day_s)`` onto ``(day_key, physical_clock_s)``."""
    detailed = assign_wav_to_day_clock_detailed(
        wav_date, wav_tod_s, wav_dur_s, day_layouts, margin_s=margin_s
    )
    if detailed is None:
        return None
    return detailed[0], detailed[1]


def fit_rigid_rod_line(
    anchors: list[tuple[float, float, float]],
    *,
    max_mad_s: float = 0.75,
) -> dict[str, Any] | None:
    """Robust Theil-Sen + weighted IRWLS fit of ``delta(t) = a * t + b``.

    ``anchors`` is a list of ``(t_clock_s, delta_s, confidence)`` where
    ``delta_s = measured_phys_s - t_clock_s``. Accommodates 1-second integer
    filename clock quantization (±0.5–1.0s) while rejecting gross outliers.
    """
    if len(anchors) < 2:
        return None
    arr = np.asarray(anchors, dtype=np.float64)
    ts = arr[:, 0]
    ds = arr[:, 1]
    confs = arr[:, 2]

    # Find dominant offset cluster first (handles bimodal battery-swap rods cleanly)
    best_cluster_mask = np.zeros(len(anchors), dtype=bool)
    for center in ds:
        m = np.abs(ds - center) <= 15.0
        if int(m.sum()) > int(best_cluster_mask.sum()):
            best_cluster_mask = m
    if int(best_cluster_mask.sum()) < 2:
        return None

    t_c = ts[best_cluster_mask]
    d_c = ds[best_cluster_mask]
    c_c = confs[best_cluster_mask]

    if len(t_c) == 2:
        if abs(float(d_c[0] - d_c[1])) > 1.2:
            return None
        b = float(np.average(d_c, weights=np.clip(c_c, 1.0, 100.0)))
        res = np.abs(ds - b)
        inliers = res <= 1.2
        return {
            "a": 0.0,
            "b": b,
            "t_ref": float(np.mean(t_c)),
            "inlier_mask": inliers,
            "inlier_count": int(inliers.sum()),
            "mad_s": float(np.median(res[inliers])),
            "max_inlier_err_s": float(np.max(res[inliers])),
        }

    # Center t around median for numerical stability
    t_ref = float(np.median(t_c))
    x = t_c - t_ref
    y = d_c
    span_s = float(np.max(x) - np.min(x))

    # Theil-Sen slope on cluster
    slopes: list[float] = []
    if span_s >= 1200.0:
        for i in range(len(x)):
            dx = x[i + 1 :] - x[i]
            dy = y[i + 1 :] - y[i]
            valid = np.abs(dx) >= 300.0
            if np.any(valid):
                slopes.extend((dy[valid] / dx[valid]).tolist())
    a = float(np.clip(np.median(slopes), -_MAX_DRIFT_PPM, _MAX_DRIFT_PPM)) if slopes else 0.0
    b = float(np.median(y - a * x))

    w_base = np.clip(np.log1p(c_c), 1.0, 8.0)
    mask = np.ones(len(x), dtype=bool)
    for _ in range(6):
        res = y - (a * x + b)
        mad = float(np.median(np.abs(res[mask]))) * 1.4826
        thresh = max(0.85, min(2.0, 4.0 * mad))
        new_mask = np.abs(res) <= thresh
        if int(new_mask.sum()) < 2:
            break
        mask = new_mask
        if span_s >= 1800.0 and int(mask.sum()) >= 3 and (np.max(x[mask]) - np.min(x[mask])) >= 1200.0:
            xm, ym, wm = x[mask], y[mask], w_base[mask]
            A = np.column_stack([xm, np.ones_like(xm)])
            params = np.linalg.lstsq(A * wm[:, None], ym * wm, rcond=None)[0]
            a = float(np.clip(params[0], -_MAX_DRIFT_PPM, _MAX_DRIFT_PPM))
            b = float(np.average(ym - a * xm, weights=wm))
        else:
            a = 0.0
            b = float(np.average(y[mask], weights=w_base[mask]))

    full_res = np.abs(ds - (a * (ts - t_ref) + b))
    inlier_mask = full_res <= max(1.0, 4.0 * max(0.05, float(np.median(full_res[best_cluster_mask]))))
    inlier_count = int(inlier_mask.sum())
    if inlier_count < 2:
        return None
    mad_s = float(np.median(full_res[inlier_mask]))
    if inlier_count == 2 and float(np.max(full_res[inlier_mask])) > 1.2:
        return None
    if mad_s > max_mad_s:
        return None
    return {
        "a": a,
        "b": b,
        "t_ref": t_ref,
        "inlier_mask": inlier_mask,
        "inlier_count": inlier_count,
        "mad_s": mad_s,
        "max_inlier_err_s": float(np.max(full_res[inlier_mask])),
    }


def predict_rod_phys_s(
    rod_fit: dict[str, Any],
    t_clock: float,
    t_chrono: float | None = None,
) -> float:
    t_eval = t_clock if t_chrono is None else t_chrono
    return t_clock + rod_fit["a"] * (t_eval - rod_fit["t_ref"]) + rod_fit["b"]


def _choose_anchor_indices(items: list[dict[str, Any]], max_anchors: int = 14) -> list[int]:
    """Select evenly spaced, good-duration clips across a rod's timeline."""
    n = len(items)
    if n <= max_anchors:
        return list(range(n))
    # Divide into max_anchors chronological buckets and pick the best-duration clip per bucket
    chosen: list[int] = []
    for k in range(max_anchors):
        lo = (k * n) // max_anchors
        hi = max(lo + 1, ((k + 1) * n) // max_anchors)
        best_i = max(range(lo, hi), key=lambda idx: min(float(items[idx]["dur_s"]), 300.0))
        chosen.append(best_i)
    return sorted(set(chosen))


def _refine_clip_narrow_gcc_phat(
    *,
    path: Path,
    dur_s: float,
    pred_virtual_s: float,
    day_refs: list[dict[str, Any]],
    sample_rate_16k: int,
    decode_slice_8k: Callable[[Path, float, float], np.ndarray],
    search_margin_s: float = 4.5,
    slice_dur_s: float = 28.0,
) -> tuple[float, float, list[str]] | None:
    """Multi-probe narrow-window (±4.5s) 8kHz GCC-PHAT refinement prioritizing master camera.

    Probes up to 4 well-spaced active-camera overlap windows across the WAV (always
    prioritizing the day's primary reference camera, e.g. Cam A) so quiet pauses at
    one midpoint never force a premature fallback to coarse clock propagation, and
    tightens inter-camera agreement to 35ms so a drifted secondary camera can never
    pull a 30-minute WAV off-sync.

    Returns ``(refined_virtual_start_s, best_conf, cameras)`` or ``None`` if no
    overlap contains a reliable speech peak (>= 16.0).
    """
    decim = sample_rate_16k // SR8
    all_cams = sorted(
        {str(r.get("camera") or "").strip().casefold() for r in day_refs if str(r.get("camera") or "").strip()}
    )
    primary_cam = all_cams[0] if all_cams else ""

    # Find all camera clips overlapping [pred_virtual_s, pred_virtual_s + dur_s]
    overlaps: list[tuple[float, float, float, dict[str, Any]]] = []
    for ref in day_refs:
        ov_lo = max(pred_virtual_s, float(ref["virtual_start_s"]))
        ov_hi = min(pred_virtual_s + dur_s, float(ref["virtual_end_s"]))
        ov = ov_hi - ov_lo
        if ov >= 4.0:
            overlaps.append((ov, ov_lo, ov_hi, ref))
    if not overlaps:
        return None

    # Sort overlaps: prefer primary camera with >= 8s overlap, then longest overlap
    overlaps.sort(
        key=lambda item: (
            0 if (primary_cam and str(item[3]["camera"]).strip().casefold() == primary_cam and item[0] >= 8.0) else 1,
            -item[0],
        )
    )

    # Build up to 4 well-spaced probe windows (wav_slice_start_v, win_dur)
    probe_windows: list[tuple[float, float]] = []
    probe_centers: list[float] = []
    for ov, ov_lo, ov_hi, _ref in overlaps:
        win_dur = min(slice_dur_s, max(4.0, ov - 0.5))
        mid_v = 0.5 * (ov_lo + ov_hi)
        if any(abs(mid_v - c) < 25.0 for c in probe_centers):
            continue
        slice_start_v = max(ov_lo, min(ov_hi - win_dur, mid_v - 0.5 * win_dur))
        probe_windows.append((slice_start_v, win_dur))
        probe_centers.append(mid_v)
        if len(probe_windows) >= 4:
            break

    # If there is only one long overlap (>= 60s), also probe 25% and 75% inside it
    if len(probe_windows) == 1 and overlaps[0][0] >= 60.0:
        ov0, lo0, hi0, _ = overlaps[0]
        win0 = min(slice_dur_s, max(6.0, ov0 * 0.35))
        for frac in (0.25, 0.75):
            center = lo0 + frac * ov0
            s_v = max(lo0, min(hi0 - win0, center - 0.5 * win0))
            probe_windows.append((s_v, win0))

    best_overall: tuple[float, float, list[str], int] | None = None

    for wav_slice_start_v, win_dur in probe_windows:
        wav_ss = max(0.0, wav_slice_start_v - pred_virtual_s)
        eff_win = min(win_dur, dur_s - wav_ss)
        if eff_win < 4.0:
            continue

        # Pick up to 3 distinct cameras covering this probe window (primary_cam FIRST!)
        window_refs: list[tuple[int, float, dict[str, Any]]] = []
        for _ov, _lo, _hi, ref in overlaps:
            cov = min(wav_slice_start_v + eff_win, float(ref["virtual_end_s"])) - max(
                wav_slice_start_v, float(ref["virtual_start_s"])
            )
            if cov >= 4.0:
                cam_key = str(ref["camera"]).strip().casefold()
                is_prim = 0 if (primary_cam and cam_key == primary_cam) else 1
                window_refs.append((is_prim, -cov, ref))
        if not window_refs:
            continue
        window_refs.sort(key=lambda item: (item[0], item[1]))
        picked_refs: list[dict[str, Any]] = []
        seen_cams: set[str] = set()
        for _is_prim, _ncov, ref in window_refs:
            cam_key = str(ref["camera"]).strip().casefold()
            if cam_key in seen_cams:
                continue
            seen_cams.add(cam_key)
            picked_refs.append(ref)
            if len(picked_refs) >= 3:
                break

        wav_8k = decode_slice_8k(path, wav_ss, eff_win)
        if wav_8k.size < 4 * SR8:
            continue

        hits: list[tuple[float, float, str, bool]] = []
        for ref in picked_refs:
            c_start_s = float(ref["timeline_start_samples"]) / sample_rate_16k
            ref_lo_s = max(0.0, (wav_slice_start_v - search_margin_s) - c_start_s)
            ref_hi_s = (wav_slice_start_v + eff_win + search_margin_s) - c_start_s
            if ref_hi_s - ref_lo_s < 4.0:
                continue
            try:
                mm = np.memmap(ref["cache_path"], mode="r", dtype="<f4")
                i0 = max(0, int(ref_lo_s * sample_rate_16k))
                i1 = min(mm.size, int(ref_hi_s * sample_rate_16k))
                if i1 - i0 < 4 * sample_rate_16k:
                    del mm
                    continue
                ref_8k = np.array(mm[i0:i1:decim], copy=True)
                del mm
            except OSError:
                continue
            actual_ref_start_v = c_start_s + i0 / sample_rate_16k
            match = _gcc_phat_match(ref_8k, wav_8k, SR8, full=True)
            if match is None:
                continue
            lag_8k, conf = match
            measured_v = (actual_ref_start_v + lag_8k / SR8) - wav_ss
            if conf >= 14.0:
                cam_label = str(ref["camera"]).strip()
                is_prim = bool(primary_cam and cam_label.casefold() == primary_cam)
                hits.append((measured_v, float(conf), cam_label, is_prim))

        if not hits:
            continue

        # Prefer primary camera cluster when primary camera has a clear peak (>= 20.0),
        # otherwise use the highest-confidence peak. Tight 35ms agreement prevents
        # averaging a drifted secondary camera into a half-wrong offset.
        prim_hits = [h for h in hits if h[3] and h[1] >= 20.0]
        if prim_hits:
            prim_hits.sort(key=lambda item: -item[1])
            anchor_v, anchor_conf = prim_hits[0][0], prim_hits[0][1]
        else:
            hits.sort(key=lambda item: -item[1])
            anchor_v, anchor_conf = hits[0][0], hits[0][1]

        agree = [h for h in hits if abs(h[0] - anchor_v) <= 0.035]
        best_conf = max(h[1] for h in agree)
        residual = abs(anchor_v - pred_virtual_s)
        valid = (residual <= 2.5 and (best_conf >= 16.0 or len(agree) >= 2)) or (
            len(agree) >= 2 and best_conf >= 25.0 and residual <= 4.5
        )
        if not valid:
            continue

        refined_v = float(np.median([h[0] for h in agree]))
        cams = sorted({h[2] for h in agree})
        has_prim = 1 if any(h[3] for h in agree) else 0
        cand = (refined_v, best_conf, cams, has_prim)
        if best_overall is None or (cand[3], len(cand[2]), cand[1]) > (
            best_overall[3],
            len(best_overall[2]),
            best_overall[1],
        ):
            best_overall = cand
        # Fast exit once we have a rock-solid lock (saves decoding extra probes!)
        if residual <= 2.5 and (best_conf >= 28.0 and (has_prim or len(agree) >= 2)):
            return refined_v, best_conf, cams

    if best_overall is not None:
        return best_overall[0], best_overall[1], best_overall[2]
    return None


def _extract_roll_index(name: str) -> int | None:
    stem = Path(name).stem
    m = re.search(r"(?:MIC|REC|TAKE|TRACK|FILE)[_-]?(\d+)", stem, re.IGNORECASE)
    if m:
        return int(m.group(1))
    return None


def detect_continuous_split_chains(
    items: list[dict[str, Any]],
    *,
    max_gap_s: float = 2.5,
    min_split_dur_s: float = 60.0,
) -> list[list[int]]:
    """Group chronologically sorted rod items into continuous auto-split chains (e.g. 30-min DJI splits)."""
    n = len(items)
    if n == 0:
        return []
    chains: list[list[int]] = [[0]]
    for idx in range(1, n):
        prev = items[idx - 1]
        curr = items[idx]
        prev_chrono = float(prev.get("t_chrono", prev["t_clock"]))
        curr_chrono = float(curr.get("t_chrono", curr["t_clock"]))
        prev_dur = float(prev["dur_s"])
        gap = (curr_chrono - prev_chrono) - prev_dur
        if prev_dur >= min_split_dur_s and abs(gap) <= max_gap_s:
            prev_name = prev["path"].name if isinstance(prev.get("path"), Path) else str(prev.get("name") or "")
            curr_name = curr["path"].name if isinstance(curr.get("path"), Path) else str(curr.get("name") or "")
            prev_idx = _extract_roll_index(prev_name)
            curr_idx = _extract_roll_index(curr_name)
            index_ok = (
                (prev_idx is not None and curr_idx is not None and curr_idx == prev_idx + 1)
                or (prev_idx is None and curr_idx is None and prev_dur >= 300.0)
            )
            if index_ok:
                chains[-1].append(idx)
                continue
        chains.append([idx])
    return chains


def _refine_clip_cross_mic_gcc_phat(
    *,
    path: Path,
    device: str,
    dur_s: float,
    pred_virtual_s: float,
    peer_wav_refs: list[dict[str, Any]],
    decode_slice_8k: Callable[[Path, float, float], np.ndarray],
    search_margin_s: float = 4.0,
    slice_dur_s: float = 28.0,
) -> tuple[float, float, list[str]] | None:
    """Narrow-window (±2.5s) 8kHz GCC-PHAT refinement against already-locked peer WAVs (TX01–TX04).

    Rescues lavalier/field recordings whose camera internal audio was too distant/quiet,
    as long as another transmitter recording the same scene is already waveform-locked.
    """
    overlaps: list[tuple[float, float, float, dict[str, Any]]] = []
    for ref in peer_wav_refs:
        if str(ref["device"]) == device:
            continue
        ov_lo = max(pred_virtual_s, float(ref["virtual_start_s"]))
        ov_hi = min(pred_virtual_s + dur_s, float(ref["virtual_end_s"]))
        ov = ov_hi - ov_lo
        if ov >= 8.0:
            overlaps.append((ov, ov_lo, ov_hi, ref))
    if not overlaps:
        return None
    overlaps.sort(key=lambda item: -item[0])

    picked: list[tuple[float, float, float, dict[str, Any]]] = []
    seen_devs: set[str] = set()
    for item in overlaps:
        dev = str(item[3]["device"])
        if dev in seen_devs:
            continue
        seen_devs.add(dev)
        picked.append(item)
        if len(picked) >= 2:
            break

    primary_ov, primary_lo, primary_hi, _ = picked[0]
    probe_fracs = (0.5,) if primary_ov < 90.0 else (0.25, 0.5, 0.75)

    for frac in probe_fracs:
        win_dur = min(slice_dur_s, max(6.0, primary_ov - 0.5))
        center_v = primary_lo + frac * (primary_hi - primary_lo)
        wav_slice_start_v = max(primary_lo, min(primary_hi - win_dur, center_v - 0.5 * win_dur))
        wav_ss = max(0.0, wav_slice_start_v - pred_virtual_s)
        if wav_ss + win_dur > dur_s:
            win_dur = max(6.0, dur_s - wav_ss)
        if win_dur < 6.0:
            continue

        wav_8k = decode_slice_8k(path, wav_ss, win_dur)
        if wav_8k.size < 4 * SR8:
            continue

        hits: list[tuple[float, float, str]] = []
        for _ov, _lo, _hi, ref in picked:
            peer_v0 = float(ref["virtual_start_s"])
            peer_dur = float(ref["dur_s"])
            peer_ss = max(0.0, (wav_slice_start_v - search_margin_s) - peer_v0)
            peer_end = min(peer_dur, (wav_slice_start_v + win_dur + search_margin_s) - peer_v0)
            if peer_end - peer_ss < 6.0:
                continue
            peer_8k = decode_slice_8k(ref["path"], peer_ss, peer_end - peer_ss)
            if peer_8k.size < 4 * SR8:
                continue
            actual_peer_start_v = peer_v0 + peer_ss
            match = _gcc_phat_match(peer_8k, wav_8k, SR8, full=True)
            if match is None:
                continue
            lag_8k, conf = match
            measured_v = (actual_peer_start_v + lag_8k / SR8) - wav_ss
            if conf >= 14.0:
                hits.append((measured_v, float(conf), str(ref["device"])))

        if not hits:
            continue
        hits.sort(key=lambda item: -item[1])
        best_v, best_conf, _ = hits[0]
        agree = [h for h in hits if abs(h[0] - best_v) <= 0.035]
        residual = abs(best_v - pred_virtual_s)
        if residual <= 2.5 and (best_conf >= 16.0 or len(agree) >= 2):
            refined_v = float(np.median([h[0] for h in agree]))
            return refined_v, best_conf, sorted({h[2] for h in agree})
        if len(agree) >= 2 and best_conf >= 25.0:
            refined_v = float(np.median([h[0] for h in agree]))
            return refined_v, best_conf, sorted({h[2] for h in agree})

    return None


def align_device_rods(
    *,
    candidates: list[dict[str, Any]],
    local_paths: dict[str, Path],
    day_layouts: list[dict[str, Any]],
    refs_by_day: dict[str, list[dict[str, Any]]],
    parse_clock_hint: Callable[[dict[str, Any]], tuple[str, float | None]],
    decode_full_8k: Callable[[Path], np.ndarray],
    decode_slice_8k: Callable[[Path, float, float], np.ndarray],
    has_active_camera_overlap: Callable[[dict[str, Any], float, float], bool],
    sample_rate_16k: int = 16000,
    check_cancelled: Callable[[], None] = lambda: None,
    log: Callable[[str], None] = lambda _msg: None,
    max_workers: int = 6,
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Solve all recorder rigid rods and return ``(resolved_by_media_id, device_by_media_id)``.

    Any WAV that cannot be placed by a locked rigid rod (e.g. clockless stray file,
    uncalibrated single-file device) is omitted from ``resolved_by_media_id`` so
    the caller can route it to the fast BLAS fallback.
    """
    layout_by_day = {str(item["day"]): item for item in day_layouts}
    device_by_id: dict[str, str] = {}
    rods: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)

    unassigned_clocked: list[dict[str, Any]] = []
    for row in candidates:
        identity = str(row.get("media_id") or "")
        path = local_paths.get(identity)
        device = infer_recording_device(row, path)
        if device:
            device_by_id[identity] = device
        if row.get("status") != "unverified_candidate" or not path:
            continue
        channels = int(row.get("channels", 0) or 0)
        sr_orig = int(row.get("sample_rate", 0) or 0)
        sc_orig = int(row.get("sample_count", 0) or 0)
        if not 1 <= channels <= 32 or sr_orig <= 0 or sc_orig <= 0:
            continue
        exact_dur = Fraction(sc_orig, sr_orig)
        dur_s = float(exact_dur)
        if not 4.0 <= dur_s <= 4 * 3600:
            continue
        wav_date, wav_tod_s = parse_clock_hint(row)
        if wav_tod_s is None or not device:
            continue
        assigned = assign_wav_to_day_clock_detailed(wav_date, wav_tod_s, dur_s, day_layouts)
        if assigned is None:
            if wav_date:
                unassigned_clocked.append(
                    {
                        "media_id": identity,
                        "device": device,
                        "wav_date": wav_date,
                        "wav_tod_s": wav_tod_s,
                        "dur_s": dur_s,
                    }
                )
            continue
        day_key, t_clock, t_chrono = assigned
        rods[(day_key, device)].append(
            {
                "row": row,
                "media_id": identity,
                "path": path,
                "day": day_key,
                "device": device,
                "t_clock": t_clock,
                "t_chrono": t_chrono,
                "dur_s": dur_s,
                "exact_dur": exact_dur,
                "measurement_count": int(exact_dur * sample_rate_16k),
            }
        )

    # Sort each rod chronologically (daytime before overnight tail) so anchor spacing & split-chaining align
    for items in rods.values():
        items.sort(key=lambda item: (item["t_chrono"], item["path"].name))

    # Step 1: Collect anchor tasks across all rods with >= 2 clips (8 evenly spaced anchors per rod)
    anchor_tasks: list[tuple[tuple[str, str], int, dict[str, Any]]] = []
    for rod_key, items in sorted(rods.items()):
        if len(items) < 2:
            continue
        for idx in _choose_anchor_indices(items, max_anchors=8):
            anchor_tasks.append((rod_key, idx, items[idx]))

    if not anchor_tasks:
        return {}, device_by_id

    log(f"设备刚杆建模：正在校准 {len(rods)} 组录音设备（抽样 {len(anchor_tasks)} 条锚点）…")

    def _measure_anchor(
        task: tuple[tuple[str, str], int, dict[str, Any]],
        margin_s: float = 180.0,
    ) -> tuple[tuple[str, str], int, dict[str, Any] | None]:
        check_cancelled()
        rod_key, idx, item = task
        day_key = item["day"]
        layout = layout_by_day[day_key]
        day_refs = refs_by_day.get(day_key) or []
        p0 = float(layout["physical_zero"])
        v0 = float(layout["virtual_start_s"])
        prior_v = v0 + (item["t_clock"] - p0)
        dur_s = item["dur_s"]
        # Decode up to 240s centered on the densest active-camera overlap (fast I/O AND guaranteed dialogue!)
        nearby_all = [
            r for r in day_refs
            if r["virtual_end_s"] >= prior_v - margin_s and r["virtual_start_s"] <= prior_v + dur_s + margin_s
        ]
        if not nearby_all:
            return rod_key, idx, None
        if dur_s > 250.0:
            # Find an overlapping camera clip inside [prior_v, prior_v + dur_s]
            ov_clips = [
                r for r in nearby_all
                if min(prior_v + dur_s, float(r["virtual_end_s"])) - max(prior_v, float(r["virtual_start_s"])) >= 4.0
            ]
            if ov_clips:
                best_clip = max(ov_clips, key=lambda r: float(r["duration_s"]))
                center_in_wav = max(0.0, min(dur_s - 60.0, float(best_clip["virtual_start_s"]) - prior_v))
                slice_ss = max(0.0, center_in_wav - 60.0)
            else:
                slice_ss = 0.0
            probe_dur = min(240.0, dur_s - slice_ss)
            wav_8k = decode_slice_8k(item["path"], slice_ss, probe_dur)
            slice_prior_v = prior_v + slice_ss
            nearby = [
                r for r in nearby_all
                if r["virtual_end_s"] >= slice_prior_v - margin_s and r["virtual_start_s"] <= slice_prior_v + probe_dur + margin_s
            ]
        else:
            slice_ss = 0.0
            wav_8k = decode_full_8k(item["path"])
            slice_prior_v = prior_v
            nearby = nearby_all
        if wav_8k.size < 4 * SR8 or not nearby:
            return rod_key, idx, None
        res = solve_timecode_guided_gcc_phat(
            wav_8k,
            item["measurement_count"],
            nearby,
            prior_virtual_start_s=slice_prior_v,
            sample_rate_16k=sample_rate_16k,
            check_cancelled=check_cancelled,
        )
        if res["status"] == "aligned":
            if slice_ss > 0.0:
                # Shift slice start back to full-WAV start
                adj_16k = int(res["timeline_start_samples"]) - round(slice_ss * sample_rate_16k)
                sec = Fraction(adj_16k, sample_rate_16k)
                res["timeline_start_samples"] = adj_16k
                res["timeline_start_seconds"] = [sec.numerator, sec.denominator]
            return rod_key, idx, res
        return rod_key, idx, None

    anchor_results: dict[tuple[str, str], dict[int, dict[str, Any]]] = defaultdict(dict)
    done_anchors = 0
    total_anchors = len(anchor_tasks)
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_measure_anchor, task, 180.0) for task in anchor_tasks]
        for future in as_completed(futures):
            check_cancelled()
            rod_key, idx, res = future.result()
            if res is not None:
                anchor_results[rod_key][idx] = res
            done_anchors += 1
            if done_anchors % 16 == 0 or done_anchors == total_anchors:
                log(f"设备刚杆锚点校准 {done_anchors}/{total_anchors}…")

    # Wide-window rescue ONLY for rods that got < 2 anchor hits at ±180s (e.g. device clock off by 10+ minutes)
    wide_tasks: list[tuple[tuple[str, str], int, dict[str, Any]]] = []
    for rod_key, items in sorted(rods.items()):
        if len(items) < 2 or len(anchor_results.get(rod_key) or {}) >= 2:
            continue
        for idx in _choose_anchor_indices(items, max_anchors=5):
            if idx not in (anchor_results.get(rod_key) or {}):
                wide_tasks.append((rod_key, idx, items[idx]))
    if wide_tasks:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(_measure_anchor, task, 900.0) for task in wide_tasks]
            for future in as_completed(futures):
                check_cancelled()
                rod_key, idx, res = future.result()
                if res is not None:
                    anchor_results[rod_key][idx] = res

    # Step 2: Fit rigid-rod clock models per (day, device), supporting battery-swap splits
    rod_segments: dict[tuple[str, str], list[tuple[float, float, dict[str, Any]]]] = {}
    locked_summary: list[str] = []
    for rod_key, items in sorted(rods.items()):
        day_key, device = rod_key
        layout = layout_by_day[day_key]
        p0 = float(layout["physical_zero"])
        v0 = float(layout["virtual_start_s"])
        measured = anchor_results.get(rod_key) or {}
        pts: list[tuple[float, float, float]] = []
        for idx, res in sorted(measured.items()):
            meas_v = float(Fraction(*res["timeline_start_seconds"]))
            meas_phys = p0 + (meas_v - v0)
            t_clk = items[idx]["t_clock"]
            t_chr = items[idx]["t_chrono"]
            conf = float(res.get("confidence", 20.0))
            pts.append((t_chr, meas_phys - t_clk, conf))
        primary = fit_rigid_rod_line(pts)
        if primary is None:
            continue

        segs: list[tuple[float, float, dict[str, Any]]] = [(-1e18, 1e18, primary)]
        # Check if outliers form a clean secondary segment (e.g. mid-day battery swap clock reset)
        outliers = [pt for pt, ok in zip(pts, primary["inlier_mask"]) if not ok]
        if len(outliers) >= 2:
            secondary = fit_rigid_rod_line(outliers)
            if secondary is not None:
                inlier_ts = [pt[0] for pt, ok in zip(pts, primary["inlier_mask"]) if ok]
                out_ts = [pt[0] for pt, ok in zip(outliers, secondary["inlier_mask"]) if ok]
                if inlier_ts and out_ts:
                    if min(out_ts) > max(inlier_ts):
                        split_t = 0.5 * (max(inlier_ts) + min(out_ts))
                        segs = [(-1e18, split_t, primary), (split_t, 1e18, secondary)]
                    elif max(out_ts) < min(inlier_ts):
                        split_t = 0.5 * (max(out_ts) + min(inlier_ts))
                        segs = [(-1e18, split_t, secondary), (split_t, 1e18, primary)]
        rod_segments[rod_key] = segs
        locked_summary.append(
            f"{day_key}/{device} (Δ={primary['b']:+.2f}s, MAD={primary['mad_s']*1000:.1f}ms, {primary['inlier_count']}锚点)"
        )

    if locked_summary:
        log("设备刚杆锁定：" + "；".join(locked_summary))

    # Step 3: Resolve EVERY member of every locked rod in parallel (~15ms/clip!)
    resolved: dict[str, dict[str, Any]] = {}
    member_meta: dict[str, tuple[tuple[str, str], int, dict[str, Any], dict[str, Any], float]] = {}
    member_tasks: list[tuple[tuple[str, str], int, dict[str, Any], dict[str, Any]]] = []
    rejected_outliers = 0
    for rod_key, segs in rod_segments.items():
        items = rods[rod_key]
        measured = anchor_results.get(rod_key) or {}
        layout = layout_by_day[rod_key[0]]
        p0 = float(layout["physical_zero"])
        v0 = float(layout["virtual_start_s"])
        for idx, item in enumerate(items):
            seg_fit = next((f for lo, hi, f in segs if lo <= item["t_chrono"] < hi), segs[0][2])
            pred_phys_s = predict_rod_phys_s(seg_fit, item["t_clock"], item["t_chrono"])
            pred_virtual_s = v0 + (pred_phys_s - p0)
            member_meta[item["media_id"]] = (rod_key, idx, item, seg_fit, pred_virtual_s)
            if idx in measured:
                res = dict(measured[idx])
                meas_v = float(Fraction(*res["timeline_start_seconds"]))
                anchor_inlier_tol_s = min(3.5, max(2.5, 4.0 * max(0.25, float(seg_fit["mad_s"]))))
                if abs(meas_v - pred_virtual_s) <= anchor_inlier_tol_s:
                    res["device"] = item["device"]
                    res["alignment_basis"] = "rod_anchor_verified"
                    res["rod_residual_ms"] = round((meas_v - pred_virtual_s) * 1000.0, 2)
                    res["rod_mad_ms"] = round(seg_fit["mad_s"] * 1000.0, 2)
                    resolved[item["media_id"]] = res
                    continue
                rejected_outliers += 1
            member_tasks.append((rod_key, idx, item, seg_fit))
    if rejected_outliers:
        log(f"设备刚杆离群锚点剔除：{rejected_outliers} 条（已转入窄窗精锁）")

    def _resolve_member(task: tuple[tuple[str, str], int, dict[str, Any], dict[str, Any]]) -> tuple[str, dict[str, Any]]:
        check_cancelled()
        _rod_key, _idx, item, seg_fit = task
        day_key = item["day"]
        layout = layout_by_day[day_key]
        p0 = float(layout["physical_zero"])
        v0 = float(layout["virtual_start_s"])
        dur_s = item["dur_s"]
        pred_phys_s = predict_rod_phys_s(seg_fit, item["t_clock"], item["t_chrono"])
        pred_virtual_s = v0 + (pred_phys_s - p0)

        # 0.1ms check: skip recordings purely outside all active camera spans
        if not has_active_camera_overlap(layout, pred_phys_s - p0, pred_phys_s - p0 + dur_s):
            return item["media_id"], {
                "status": "unresolved",
                "reason": "outside_active_camera_coverage",
                "method": "waveform_alignment",
                "scope": "continuous_roll_gcc_phat",
                "day": day_key,
                "device": item["device"],
                "alignment_basis": "rod_outside_camera_coverage",
            }

        # Fast ±2.5s narrow-window sub-millisecond GCC-PHAT refinement
        refined = _refine_clip_narrow_gcc_phat(
            path=item["path"],
            dur_s=dur_s,
            pred_virtual_s=pred_virtual_s,
            day_refs=refs_by_day.get(day_key) or [],
            sample_rate_16k=sample_rate_16k,
            decode_slice_8k=decode_slice_8k,
        )
        if refined is not None:
            final_v, conf, cams = refined
            target_16k = round(final_v * sample_rate_16k)
            sec = Fraction(target_16k, sample_rate_16k)
            return item["media_id"], {
                "status": "aligned",
                "reason": "",
                "method": "waveform_alignment",
                "scope": "continuous_roll_gcc_phat",
                "sample_rate": sample_rate_16k,
                "timeline_start_samples": target_16k,
                "timeline_start_seconds": [sec.numerator, sec.denominator],
                "recording_samples": item["measurement_count"],
                "anchor_count": max(1, len(cams)),
                "confidence": round(conf, 2),
                "cameras": cams,
                "device": item["device"],
                "timecode_guided": True,
                "alignment_basis": "rod_waveform_refined",
                "rod_residual_ms": round((final_v - pred_virtual_s) * 1000.0, 2),
                "rod_mad_ms": round(seg_fit["mad_s"] * 1000.0, 2),
                "rod_anchors": seg_fit["inlier_count"],
            }

        # Quiet / ambience / room-tone / non-speaking take: preserve via locked rigid-rod clock!
        target_16k = round(pred_virtual_s * sample_rate_16k)
        sec = Fraction(target_16k, sample_rate_16k)
        return item["media_id"], {
            "status": "aligned",
            "reason": "",
            "method": "rigid_rod_clock",
            "scope": "continuous_roll_gcc_phat",
            "sample_rate": sample_rate_16k,
            "timeline_start_samples": target_16k,
            "timeline_start_seconds": [sec.numerator, sec.denominator],
            "recording_samples": item["measurement_count"],
            "anchor_count": seg_fit["inlier_count"],
            "confidence": 0.0,
            "cameras": [],
            "device": item["device"],
            "timecode_guided": True,
            "alignment_basis": "rod_clock_propagated",
            "rod_mad_ms": round(seg_fit["mad_s"] * 1000.0, 2),
            "rod_anchors": seg_fit["inlier_count"],
        }

    if member_tasks:
        done_members = 0
        total_members = len(member_tasks)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(_resolve_member, task) for task in member_tasks]
            for future in as_completed(futures):
                check_cancelled()
                mid, res = future.result()
                resolved[mid] = res
                done_members += 1
                if done_members % 25 == 0 or done_members == total_members:
                    log(f"刚杆精锁与环境音补全 {done_members}/{total_members}…")

    # Step 4: Cross-mic WAV-to-WAV cross-verification for remaining clock-propagated clips
    locked_wav_refs_by_day: dict[str, list[dict[str, Any]]] = defaultdict(list)
    cross_mic_tasks: list[tuple[str, dict[str, Any], dict[str, Any], float]] = []
    for mid, res in resolved.items():
        meta = member_meta.get(mid)
        if meta is None:
            continue
        _rod_key, _idx, item, seg_fit, pred_virtual_s = meta
        basis = str(res.get("alignment_basis") or "")
        if res.get("status") == "aligned" and basis in {"rod_anchor_verified", "rod_waveform_refined"}:
            v_start = float(Fraction(*res["timeline_start_seconds"]))
            locked_wav_refs_by_day[item["day"]].append(
                {
                    "media_id": mid,
                    "device": item["device"],
                    "path": item["path"],
                    "virtual_start_s": v_start,
                    "virtual_end_s": v_start + item["dur_s"],
                    "dur_s": item["dur_s"],
                }
            )
        elif res.get("status") == "aligned" and basis == "rod_clock_propagated":
            cross_mic_tasks.append((mid, item, seg_fit, pred_virtual_s))

    def _run_cross_mic(
        task: tuple[str, dict[str, Any], dict[str, Any], float],
    ) -> tuple[str, dict[str, Any] | None]:
        check_cancelled()
        mid, item, seg_fit, pred_virtual_s = task
        peers = locked_wav_refs_by_day.get(item["day"]) or []
        if not peers:
            return mid, None
        refined = _refine_clip_cross_mic_gcc_phat(
            path=item["path"],
            device=item["device"],
            dur_s=item["dur_s"],
            pred_virtual_s=pred_virtual_s,
            peer_wav_refs=peers,
            decode_slice_8k=decode_slice_8k,
        )
        if refined is None:
            return mid, None
        final_v, conf, peer_devs = refined
        target_16k = round(final_v * sample_rate_16k)
        sec = Fraction(target_16k, sample_rate_16k)
        return mid, {
            "status": "aligned",
            "reason": "",
            "method": "waveform_alignment",
            "scope": "continuous_roll_gcc_phat",
            "sample_rate": sample_rate_16k,
            "timeline_start_samples": target_16k,
            "timeline_start_seconds": [sec.numerator, sec.denominator],
            "recording_samples": item["measurement_count"],
            "anchor_count": max(1, len(peer_devs)),
            "confidence": round(conf, 2),
            "cameras": [],
            "cross_mic_peers": peer_devs,
            "device": item["device"],
            "timecode_guided": True,
            "alignment_basis": "rod_cross_mic_refined",
            "rod_residual_ms": round((final_v - pred_virtual_s) * 1000.0, 2),
            "rod_mad_ms": round(seg_fit["mad_s"] * 1000.0, 2),
            "rod_anchors": seg_fit["inlier_count"],
        }

    cross_mic_hits = 0
    if cross_mic_tasks:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [pool.submit(_run_cross_mic, task) for task in cross_mic_tasks]
            for future in as_completed(futures):
                check_cancelled()
                mid, upgraded = future.result()
                if upgraded is not None:
                    resolved[mid] = upgraded
                    cross_mic_hits += 1
        if cross_mic_hits:
            log(f"跨无线麦波形互证：额外精锁 {cross_mic_hits}/{len(cross_mic_tasks)} 条弱机内声录音")

    # Step 5: Exact sample-count continuous split-file chaining (e.g. 30-min DJI auto-split rolls)
    waveform_locked_bases = {"rod_anchor_verified", "rod_waveform_refined", "rod_cross_mic_refined"}
    split_upgraded = 0
    split_excluded = 0
    for rod_key, segs in rod_segments.items():
        day_key, _device = rod_key
        items = rods[rod_key]
        layout = layout_by_day[day_key]
        p0 = float(layout["physical_zero"])
        v0 = float(layout["virtual_start_s"])
        for chain in detect_continuous_split_chains(items):
            if len(chain) < 2:
                continue
            locked_chrono: dict[int, float] = {}
            for pos_idx in chain:
                mid = items[pos_idx]["media_id"]
                res = resolved.get(mid)
                if res and res.get("status") == "aligned" and str(res.get("alignment_basis") or "") in waveform_locked_bases:
                    meas_v = float(Fraction(*res["timeline_start_seconds"]))
                    meas_phys = p0 + (meas_v - v0)
                    locked_chrono[pos_idx] = meas_phys + (items[pos_idx]["t_chrono"] - items[pos_idx]["t_clock"])
            if not locked_chrono:
                continue

            # Precompute exact cumulative duration offsets from chain[0]
            cum_exact: dict[int, Fraction] = {chain[0]: Fraction(0)}
            running = Fraction(0)
            for k in range(len(chain) - 1):
                running += items[chain[k]]["exact_dur"]
                cum_exact[chain[k + 1]] = running

            for pos_idx in chain:
                if pos_idx in locked_chrono:
                    continue
                item = items[pos_idx]
                mid = item["media_id"]
                left_locked = [r for r in locked_chrono if r < pos_idx]
                right_locked = [r for r in locked_chrono if r > pos_idx]

                chained_chrono: float | None = None
                source_idx: int
                if left_locked and right_locked:
                    rl = max(left_locked)
                    rr = min(right_locked)
                    imp_l = locked_chrono[rl] + float(cum_exact[pos_idx] - cum_exact[rl])
                    imp_r = locked_chrono[rr] - float(cum_exact[rr] - cum_exact[pos_idx])
                    if abs(imp_l - imp_r) > 0.5:
                        continue
                    chained_chrono = 0.5 * (imp_l + imp_r)
                    source_idx = rl if (pos_idx - rl) <= (rr - pos_idx) else rr
                elif left_locked:
                    rl = max(left_locked)
                    chained_chrono = locked_chrono[rl] + float(cum_exact[pos_idx] - cum_exact[rl])
                    source_idx = rl
                else:
                    rr = min(right_locked)
                    chained_chrono = locked_chrono[rr] - float(cum_exact[rr] - cum_exact[pos_idx])
                    source_idx = rr

                chained_phys = chained_chrono - (item["t_chrono"] - item["t_clock"])
                chained_v = v0 + (chained_phys - p0)
                seg_fit = next((f for lo, hi, f in segs if lo <= item["t_chrono"] < hi), segs[0][2])
                pred_phys = predict_rod_phys_s(seg_fit, item["t_clock"], item["t_chrono"])
                pred_v = v0 + (pred_phys - p0)
                if abs(chained_v - pred_v) > 3.0:
                    continue

                source_mid = items[source_idx]["media_id"]
                if not has_active_camera_overlap(layout, chained_phys - p0, chained_phys - p0 + item["dur_s"]):
                    resolved[mid] = {
                        "status": "unresolved",
                        "reason": "outside_active_camera_coverage",
                        "method": "split_chain_clock",
                        "scope": "continuous_roll_gcc_phat",
                        "day": day_key,
                        "device": item["device"],
                        "alignment_basis": "rod_split_chain_outside_camera",
                        "split_chain_source_media_id": source_mid,
                    }
                    split_excluded += 1
                    continue

                target_16k = round(chained_v * sample_rate_16k)
                sec = Fraction(target_16k, sample_rate_16k)
                resolved[mid] = {
                    "status": "aligned",
                    "reason": "",
                    "method": "split_chain_clock",
                    "scope": "continuous_roll_gcc_phat",
                    "sample_rate": sample_rate_16k,
                    "timeline_start_samples": target_16k,
                    "timeline_start_seconds": [sec.numerator, sec.denominator],
                    "recording_samples": item["measurement_count"],
                    "anchor_count": seg_fit["inlier_count"],
                    "confidence": 0.0,
                    "cameras": [],
                    "device": item["device"],
                    "timecode_guided": True,
                    "alignment_basis": "rod_split_chain_propagated",
                    "split_chain_source_media_id": source_mid,
                    "rod_residual_ms": round((chained_v - pred_v) * 1000.0, 2),
                    "rod_mad_ms": round(seg_fit["mad_s"] * 1000.0, 2),
                    "rod_anchors": seg_fit["inlier_count"],
                }
                split_upgraded += 1

    if split_upgraded or split_excluded:
        log(f"连续分卷采样点接力：精锁 {split_upgraded} 条相邻分卷，确认无画面排除 {split_excluded} 条")

    # Step 5.5: Physical single-transmitter non-overlap guard
    collision_repaired = 0
    for rod_key, _segs in rod_segments.items():
        items = rods[rod_key]
        aligned_indices: list[int] = []
        for idx, item in enumerate(items):
            res = resolved.get(item["media_id"])
            if res and res.get("status") == "aligned":
                aligned_indices.append(idx)
        for pos in range(1, len(aligned_indices)):
            prev_idx = aligned_indices[pos - 1]
            curr_idx = aligned_indices[pos]
            prev_item = items[prev_idx]
            curr_item = items[curr_idx]
            prev_res = resolved[prev_item["media_id"]]
            curr_res = resolved[curr_item["media_id"]]
            prev_v = float(Fraction(*prev_res["timeline_start_seconds"]))
            curr_v = float(Fraction(*curr_res["timeline_start_seconds"]))
            ov = min(prev_v + prev_item["dur_s"], curr_v + curr_item["dur_s"]) - max(prev_v, curr_v)
            if ov <= 2.5:
                continue
            _rk_p, _ip, _itp, seg_p, pred_p = member_meta[prev_item["media_id"]]
            _rk_c, _ic, _itc, seg_c, pred_c = member_meta[curr_item["media_id"]]
            err_p = abs(prev_v - pred_p)
            err_c = abs(curr_v - pred_c)
            demote_item, demote_seg, demote_pred = (
                (curr_item, seg_c, pred_c) if err_c >= err_p else (prev_item, seg_p, pred_p)
            )
            if max(err_p, err_c) <= 2.5:
                continue
            target_16k = round(demote_pred * sample_rate_16k)
            sec = Fraction(target_16k, sample_rate_16k)
            resolved[demote_item["media_id"]] = {
                "status": "aligned",
                "reason": "",
                "method": "rigid_rod_clock",
                "scope": "continuous_roll_gcc_phat",
                "sample_rate": sample_rate_16k,
                "timeline_start_samples": target_16k,
                "timeline_start_seconds": [sec.numerator, sec.denominator],
                "recording_samples": demote_item["measurement_count"],
                "anchor_count": demote_seg["inlier_count"],
                "confidence": 0.0,
                "cameras": [],
                "device": demote_item["device"],
                "timecode_guided": True,
                "alignment_basis": "rod_clock_propagated",
                "rod_mad_ms": round(demote_seg["mad_s"] * 1000.0, 2),
                "rod_anchors": demote_seg["inlier_count"],
            }
            collision_repaired += 1
    if collision_repaired:
        log(f"单机位物理防重叠修正：{collision_repaired} 条异常重叠已回退至刚杆时钟")

    # Step 6: Fast-exclude pre-call-time / post-wrap WAVs whose device rod is already locked on that calendar date
    # (prevents loading the entire 3,000-clip fingerprint index just for 2-3 off-set clips recorded before call time!)
    day_by_primary_date = {
        _day_base_date(layout): str(layout["day"])
        for layout in day_layouts
        if _day_base_date(layout)
    }
    for extra in unassigned_clocked:
        mid = extra["media_id"]
        if mid in resolved:
            continue
        day_for_date = day_by_primary_date.get(extra["wav_date"])
        if not day_for_date:
            continue
        segs = rod_segments.get((day_for_date, extra["device"]))
        if not segs:
            continue
        seg_fit = next((f for lo, hi, f in segs if lo <= extra["wav_tod_s"] < hi), segs[0][2])
        # Verify the device clock offset is sane (|b| < 600s) so we only fast-exclude genuine off-set recordings
        if abs(float(seg_fit["b"])) > 600.0:
            continue
        layout = layout_by_day[day_for_date]
        p0 = float(layout["physical_zero"])
        pred_phys = predict_rod_phys_s(seg_fit, extra["wav_tod_s"], extra["wav_tod_s"])
        if not has_active_camera_overlap(layout, pred_phys - p0, pred_phys - p0 + extra["dur_s"]):
            resolved[mid] = {
                "status": "unresolved",
                "reason": "original_range_outside_master",
                "method": "rigid_rod_clock",
                "scope": "continuous_roll_gcc_phat",
                "day": day_for_date,
                "device": extra["device"],
                "alignment_basis": "rod_outside_shoot_window",
            }

    return resolved, device_by_id
