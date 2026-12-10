#!/usr/bin/env python3
"""通用多机位音频同步引擎：TC prior + 音频互相关 + 鲁棒联合拟合。

模型：每台相机的 timecode (TC) 自由连续走（已验证）。因此每台相机是一根
"刚杆"：同一相机内片段位置由 TC 严格给出；相机之间由参考轴上的缓慢变化
仿射修正 delta(t) = a*t + b 联系。音频互相关在大量锚点上测出真实机位差；
鲁棒拟合剔除错误匹配；最后每个片段得到全局位置。

通用性：机位数、帧率、分辨率、目录命名、天命名全部来自 project_config，
不做任何硬编码猜测。参考相机取 cam_list[0]（按字母排序，如 A）。
"""
import numpy as np, pandas as pd, os, sys
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import Pool
from scipy.fft import irfft, next_fast_len, rfft, rfftfreq
from scipy.signal import correlate as scipy_correlate

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from project_config import get_config

cfg = get_config()
SR = 8000          # correlation sample rate (decimated from 16k cache)
WORK = cfg.WORK or "/tmp/syncwork"
AUDIO_CACHE = cfg.AUDIO_CACHE or f"{WORK}/audio"
CAND_MARGIN = 140.0   # 候选窗口：TC 先验 ± margin 秒
MAX_DRIFT_PPM = 200e-6  # 物理晶振漂移上界 ±200 ppm（约 ±0.72s/小时）

# ---------------------------------------------------------------- data loading
def tc_to_sec(s, fps=None):
    fps = fps or cfg.fps
    try:
        h, m, sec, f = s.split(":")
        return int(h)*3600 + int(m)*60 + int(sec) + int(f)/fps
    except Exception:
        return np.nan

def load_data():
    inv = pd.read_csv(f"{WORK}/index.tsv", sep="\t", header=None,
                      names=["id", "day", "cam", "dir", "file"])
    dur = pd.read_csv(f"{WORK}/durations.tsv", sep="\t", header=None,
                      names=["dir", "file", "dur", "size"])
    tc = pd.read_csv(f"{WORK}/tc.tsv", sep="\t", header=None,
                     names=["dir", "file", "tc", "creation"])
    df = inv.merge(dur, on=["dir", "file"]).merge(tc, on=["dir", "file"])
    df["dur"] = pd.to_numeric(df["dur"], errors="coerce")
    df["tc_s"] = df["tc"].apply(tc_to_sec)
    df["day"] = df["day"].astype(str)
    df["cam"] = df["cam"].astype(str)
    # clipn：优先取文件名里的片段序号（如 C001 → 1）；取不到则按 天/相机 内
    # TC 顺序编号，保证每个相机内部编号唯一
    clip = df["file"].str.extract(r".*[Cc](\d+)", expand=False)
    df["clipn"] = pd.to_numeric(clip, errors="coerce")
    missing = df["clipn"].isna()
    if missing.any():
        for (day, cam), idx in df.groupby(["day", "cam"]).groups.items():
            sub = df.loc[idx].sort_values(["tc_s", "file"])
            for k, (i, _) in enumerate(sub.iterrows(), 1):
                if df.at[i, "clipn"] != df.at[i, "clipn"]:  # NaN 判等
                    df.at[i, "clipn"] = k
    df["clipn"] = df["clipn"].astype(int)
    # SMPTE clock labels wrap at midnight. Keep file-number chronology within
    # each shooting day/camera before fitting its continuous recording clock.
    # A smaller rollback is a clock reset, not evidence of another midnight.
    clock_resets = []
    for (day, cam), idx in df.groupby(["day", "cam"]).groups.items():
        if not clip.loc[idx].notna().all():
            continue
        previous = None
        shift = 0.0
        invalid_clock = False
        for row_index, row in df.loc[idx].sort_values(["clipn", "file"]).iterrows():
            value = row["tc_s"]
            if np.isnan(value):
                continue
            if previous is not None and value < previous:
                if previous >= 18 * 3600 and value <= 6 * 3600 and previous - value > 12 * 3600:
                    shift += 24 * 3600
                else:
                    invalid_clock = True
                    break
            df.at[row_index, "tc_s"] = value + shift
            previous = value
        if invalid_clock:
            # A camera clock reset is not evidence that the media is out of
            # order. Drop this camera's TC prior and let ordinal pairing plus
            # audio correlation establish its local position.
            df.loc[idx, "tc_s"] = np.nan
            clock_resets.append(f"{day}/{cam}")
    # TC is a useful prior, not a hard prerequisite. When a camera has no
    # usable TC, use its deterministic clip order and cumulative durations as
    # a local coordinate; cross-camera audio correlation then solves the offset.
    df["anchor_s"] = np.nan
    for (day, cam), idx in df.groupby(["day", "cam"]).groups.items():
        group = df.loc[idx]
        if group["tc_s"].notna().all():
            df.loc[idx, "anchor_s"] = group["tc_s"]
            continue
        ordered = group.sort_values(["clipn", "file"])
        cursor = 0.0
        for row_index, row in ordered.iterrows():
            df.at[row_index, "anchor_s"] = cursor
            cursor += float(row["dur"] or 0.0)
    if clock_resets:
        print("  设备时间码回拨，已降级为片段顺序 + 音频互相关：" + "、".join(clock_resets), flush=True)
    return df

def load_audio(id_):
    p = f"{AUDIO_CACHE}/{id_}.f32"
    if os.path.exists(p):
        return np.fromfile(p, dtype=np.float32)
    legacy = f"{WORK}/audio/{id_}.f32"
    if os.path.exists(legacy):
        return np.fromfile(legacy, dtype=np.float32)
    return None

def decimate(x, factor=2):
    return x[::factor]

# ---------------------------------------------------------------- correlation
def preemph(x, k=0.97):
    return np.concatenate([[x[0]], x[1:] - k * x[:-1]])

def gcc_phat_offset(a, b, sr=SR, beta=0.85, low_hz=250.0, high_hz=3400.0):
    """Speech-band regularized GCC-PHAT offset: pos_a = pos_b + offset."""
    if len(a) < sr or len(b) < sr:
        return None, 0.0
    a = preemph(a - a.mean()).astype(np.float64, copy=False)
    b = preemph(b - b.mean()).astype(np.float64, copy=False)
    n = next_fast_len(len(a) + len(b) - 1)
    A = rfft(a, n=n)
    B = rfft(b, n=n)
    G = A * np.conj(B)

    freqs = rfftfreq(n, d=1.0 / sr)
    hi = min(float(high_hz), float(sr) * 0.45)
    lo = float(low_hz)
    band = (freqs >= lo) & (freqs <= hi)
    band_weight = np.zeros_like(freqs, dtype=np.float64)
    if np.any(band):
        band_weight[band] = 1.0
        # 50 Hz cosine roll-off edges
        lo_edge = (freqs >= max(0.0, lo - 50.0)) & (freqs < lo)
        if np.any(lo_edge):
            band_weight[lo_edge] = 0.5 * (1.0 - np.cos(np.pi * (freqs[lo_edge] - (lo - 50.0)) / 50.0))
        hi_edge = (freqs > hi) & (freqs <= hi + 50.0)
        if np.any(hi_edge):
            band_weight[hi_edge] = 0.5 * (1.0 + np.cos(np.pi * (freqs[hi_edge] - hi) / 50.0))
        band_energy = float(np.sum(np.abs(G[band])))
    else:
        band_energy = 0.0

    if band_energy <= 1e-12:
        band_weight = np.ones_like(freqs, dtype=np.float64)
        band_weight[0] = 0.0
        band = freqs > 0.0

    mag = np.abs(G)
    reg = float(np.median(mag[band])) * 1e-3 + 1e-12
    W = (G * band_weight) / (np.power(mag, beta) + reg)
    cc = irfft(W, n=n)

    if len(b) > 1:
        c = np.concatenate([cc[n - (len(b) - 1) :], cc[: len(a)]])
    else:
        c = cc[: len(a)]

    k = int(np.argmax(np.abs(c)))
    dk = 0.0
    if 0 < k < len(c) - 1:
        y0, y1, y2 = abs(float(c[k - 1])), abs(float(c[k])), abs(float(c[k + 1]))
        denom = y0 - 2.0 * y1 + y2
        if abs(denom) > 1e-12:
            dk = max(-0.5, min(0.5, 0.5 * (y0 - y2) / denom))
    lag = (k + dk) - (len(b) - 1)
    offset = -lag / sr

    excl = slice(max(0, k - 5 * sr), min(len(c), k + 5 * sr))
    mask = np.ones(len(c), bool)
    mask[excl] = False
    outside = c[mask]
    med = float(np.median(np.abs(outside))) + 1e-12 if outside.size else float(np.median(np.abs(c))) + 1e-12
    conf = float(np.abs(c[k]) / med)
    return float(offset), conf


def _legacy_corr_offset(a, b, sr=SR):
    if len(a) < sr or len(b) < sr:
        return None, 0.0
    a = preemph(a - a.mean()); b = preemph(b - b.mean())
    a = a / (np.linalg.norm(a) + 1e-9); b = b / (np.linalg.norm(b) + 1e-9)
    c = scipy_correlate(a, b, mode="full", method="fft")
    k = int(np.argmax(np.abs(c)))
    lag = k - (len(b) - 1)
    offset = -lag / sr
    excl = slice(max(0, k - 5*sr), min(len(c), k + 5*sr))
    mask = np.ones(len(c), bool); mask[excl] = False
    med = np.median(np.abs(c[mask])) + 1e-12
    conf = float(np.abs(c[k]) / med)
    return offset, conf


def corr_offset(a, b, sr=SR):
    """Real-time offset of a relative to b: pos_a = pos_b + offset.
    (Verified: corr_offset returns pos_a - pos_b, NOT pos_b - pos_a.)
    a, b: float32 mono arrays at sr."""
    if len(a) < sr or len(b) < sr:
        return None, 0.0
    offset, conf = gcc_phat_offset(a, b, sr=sr)
    if conf >= 8.0 and offset is not None:
        return offset, conf
    leg_offset, leg_conf = _legacy_corr_offset(a, b, sr=sr)
    if leg_offset is not None and leg_conf > conf:
        return leg_offset, leg_conf
    return offset, conf

# ---------------------------------------------------------------- matching
def build_blocks(df, day, cam):
    g = df[(df["day"] == day) & (df["cam"] == cam)].sort_values("tc_s").reset_index(drop=True)
    return g

def make_candidates(gX, gY, prior_delta, margin):
    """For each clip in X, candidate clip indices in Y whose TC is near
    TC_X + prior_delta (prior_delta = TC_Y - TC_X approx) within margin."""
    tcX = gX["tc_s"].values; tcY = gY["tc_s"].values
    cand = []
    for i, tx in enumerate(tcX):
        lo, hi = tx + prior_delta - margin, tx + prior_delta + margin
        js = np.where((tcY >= lo) & (tcY <= hi))[0]
        cand.append((i, js))
    return cand


def make_ordinal_candidates(gX, gY):
    """Pair clips by deterministic local order when TC is unavailable.

    Audio correlation remains the authority for the actual inter-camera offset;
    ordinal pairing only limits the expensive correlation search to plausible
    neighboring clips.
    """
    y_by_clip = {}
    for j, value in enumerate(gY["clipn"].astype(int).tolist()):
        y_by_clip.setdefault(value, []).append(j)
    candidates = []
    for i, value in enumerate(gX["clipn"].astype(int).tolist()):
        js = []
        for clip_number in range(value - 1, value + 2):
            js.extend(y_by_clip.get(clip_number, []))
        candidates.append((i, np.asarray(sorted(set(js)), dtype=int)))
    return candidates

def pair_worker(args):
    """Correlate one X clip against one Y clip; return (xid, yid, offset, conf).

    A clip without an audio track is valid media, just not usable as an audio
    correlation anchor. Treat it as zero-confidence evidence instead of letting
    decimation of a missing cache crash the whole synchronization run.
    """
    xid, yid = args
    ax_raw = load_audio(xid)
    ay_raw = load_audio(yid)
    if ax_raw is None or ay_raw is None:
        return (xid, yid, None, 0.0)
    ax = decimate(ax_raw)
    ay = decimate(ay_raw)
    if len(ax) < SR or len(ay) < SR:
        return (xid, yid, None, 0.0)
    off, conf = corr_offset(ax, ay)
    return (xid, yid, off, conf)

def collect_constraints(gX, gY, cand, nproc=8, conf_thresh=5.0, min_dur=5.0):
    """Return list of (tcY, delta, conf) for ALL candidate pairs with conf >= threshold.
    delta = tcX - tcY - offset, where offset = pos_X - pos_Y (corr_offset semantics).
    With X reference (delta_X=0): delta == delta_Y(tcY) - delta_X(tcX) == delta_Y."""
    tasks = []
    meta = {}
    for i, js in cand:
        if gX.iloc[i]["dur"] < min_dur:
            continue
        for j in js:
            if gY.iloc[j]["dur"] < min_dur:
                continue
            tasks.append((str(gX.iloc[i]["id"]), str(gY.iloc[j]["id"])))
            meta[(str(gX.iloc[i]["id"]), str(gY.iloc[j]["id"]))] = (i, j)
    cons = []
    if tasks:
        with Pool(nproc) as pool:
            for xid, yid, off, conf in pool.imap_unordered(pair_worker, tasks, chunksize=64):
                if conf < conf_thresh or off is None:
                    continue
                i, j = meta[(xid, yid)]
                tcX = gX.iloc[i]["anchor_s"]; tcY = gY.iloc[j]["anchor_s"]
                if np.isnan(tcX) or np.isnan(tcY):
                    continue
                delta = tcX - tcY - off
                cons.append((tcY, delta, conf))
    return cons

# ---------------------------------------------------------------- robust fit
def robust_line(x, y, max_iter=5):
    """Theil-Sen slope + intercept, then sigma-clip, then least squares on inliers.
    Returns (a, b, inlier_mask)."""
    x = np.asarray(x, float); y = np.asarray(y, float)
    n = len(x)
    if n < 5:
        return 0.0, float(np.median(y)), np.ones(n, bool)
    # Theil-Sen slope
    slopes = []
    idx = np.random.default_rng(0).choice(n, size=min(n, 400), replace=False)
    xa, ya = x[idx], y[idx]
    for p in range(len(xa)):
        d = xa - xa[p]
        m = d != 0
        if m.sum() > 0:
            slopes.append((ya[m] - ya[p]) / d[m])
    slopes = np.concatenate(slopes) if slopes else np.array([0.0])
    a = float(np.median(slopes))
    b = float(np.median(y - a * x))
    res = y - (a * x + b)
    mad = np.median(np.abs(res)) * 1.4826 + 1e-9
    mask = np.abs(res) < 4 * mad
    for _ in range(max_iter):
        a, b = np.polyfit(x[mask], y[mask], 1)
        res = y - (a * x + b)
        mad = np.median(np.abs(res[mask])) * 1.4826 + 1e-9
        newmask = np.abs(res) < 4 * mad
        if newmask.sum() == mask.sum():
            break
        mask = newmask
    return a, b, mask

def _dense_mode_cluster(values, confs, radius=3.0):
    """Return boolean mask of the densest cluster within ``±radius`` seconds."""
    vals = np.asarray(values, dtype=np.float64)
    cs = np.asarray(confs, dtype=np.float64)
    if vals.size == 0:
        return np.zeros(0, dtype=bool)
    weights = np.clip(np.log1p(np.maximum(cs, 0.0)), 1.0, 10.0)
    best_mask = np.zeros(vals.size, dtype=bool)
    best_score = (-1, -1.0)
    for center in vals:
        m = np.abs(vals - center) <= radius
        score = (int(m.sum()), float(weights[m].sum()))
        if score > best_score:
            best_score = score
            best_mask = m
    return best_mask


def discover_tc_prior(gX, gY, t0_delta, nproc=8, margin=CAND_MARGIN):
    """Find the true coarse TC offset ``TC_Y - TC_X`` across multiple hypotheses.

    Handles cameras that start rolling mid-day (e.g. +48 min or +9.8 hours after
    the reference camera) where ``t0[Y] - t0[X]`` is completely wrong while true
    free-run timecode offset is ~0s, as well as cameras with real timezone or
    clock offsets.
    """
    tcX = gX["tc_s"].values
    tcY = gY["tc_s"].values
    durX = gX["dur"].values
    durY = gY["dur"].values

    raw_priors = [0.0, float(t0_delta)]
    valid_x = gX[gX["dur"] >= 5.0]
    valid_y = gY[gY["dur"] >= 5.0]
    if len(valid_x) and len(valid_y):
        raw_priors.append(float(valid_y["tc_s"].iloc[-1] - valid_x["tc_s"].iloc[-1]))

    # Histogram of (tcY - tcX) for similar-duration clips catches arbitrary TZ/clock offsets
    # even when neither the first nor last clip overlaps.
    long_x = np.where(durX >= 10.0)[0]
    long_y = np.where(durY >= 10.0)[0]
    if len(long_x) >= 3 and len(long_y) >= 3:
        # Cap sample size for O(1) histogram speed on huge shoots
        if len(long_x) > 120:
            long_x = long_x[np.linspace(0, len(long_x) - 1, 120, dtype=int)]
        if len(long_y) > 120:
            long_y = long_y[np.linspace(0, len(long_y) - 1, 120, dtype=int)]
        diffs = []
        for j in long_y:
            dy = durY[j]
            ty = tcY[j]
            m = np.abs(durX[long_x] - dy) <= 5.0
            if np.any(m):
                diffs.append(ty - tcX[long_x[m]])
        if diffs:
            all_d = np.concatenate(diffs)
            if all_d.size >= 3:
                bin_w = 120.0
                bins = np.floor(all_d / bin_w).astype(np.int64)
                uniq, counts = np.unique(bins, return_counts=True)
                top_idx = np.argsort(-counts)[:2]
                for idx in top_idx:
                    if counts[idx] >= 2:
                        b = uniq[idx]
                        in_bin = all_d[(bins >= b - 1) & (bins <= b + 1)]
                        if in_bin.size:
                            raw_priors.append(float(np.median(in_bin)))

    # Deduplicate candidate priors within 60s (smaller than ±140s search margin)
    priors = []
    for p in raw_priors:
        if not np.isfinite(p):
            continue
        if all(abs(p - prev) > 60.0 for prev in priors):
            priors.append(p)
    if len(priors) <= 1:
        return priors[0] if priors else float(t0_delta)

    # Probe up to 16 evenly spaced clips (>= 8s) from the smaller camera
    use_y_probe = len(gY) <= len(gX)
    probe_df = gY if use_y_probe else gX
    other_df = gX if use_y_probe else gY
    long_idx = probe_df.index[probe_df["dur"] >= 8.0].to_numpy()
    if len(long_idx) == 0:
        long_idx = probe_df.index.to_numpy()
    if len(long_idx) > 16:
        long_idx = long_idx[np.linspace(0, len(long_idx) - 1, 16, dtype=int)]
    sub_probe = probe_df.loc[long_idx].reset_index(drop=True)

    best_prior = priors[0]
    best_score = (-1, -1.0)
    for p in priors:
        if use_y_probe:
            cand = make_candidates(other_df, sub_probe, p, margin)
            cand = [(i, js) for i, js in cand if len(js) > 0]
            # Small probe batch: run in-process to avoid spawning dozens of Pools on macOS
            cons = _collect_constraints_local(other_df, sub_probe, cand, conf_thresh=18.0, min_dur=5.0)
        else:
            cand = make_candidates(sub_probe, other_df, p, margin)
            cand = [(i, js) for i, js in cand if len(js) > 0]
            cons = _collect_constraints_local(sub_probe, other_df, cand, conf_thresh=18.0, min_dur=5.0)
        if not cons:
            score = (0, 0.0)
        else:
            ds = np.array([c[1] for c in cons], dtype=np.float64)
            cs = np.array([c[2] for c in cons], dtype=np.float64)
            mask = _dense_mode_cluster(ds, cs, radius=3.0)
            score = (int(mask.sum()), float(np.log1p(cs[mask]).sum()))
        if score > best_score:
            best_score = score
            best_prior = p
        # Decisive early exit: >= 6 tightly clustered high-confidence inliers
        if score[0] >= 6 and score[1] >= 22.0:
            break
    return float(best_prior)


def _collect_constraints_local(gX, gY, cand, conf_thresh=18.0, min_dur=5.0):
    """Lightweight single-process constraint probe (avoids Pool spawn overhead on small batches)."""
    cons = []
    for i, js in cand:
        if gX.iloc[i]["dur"] < min_dur:
            continue
        xid = str(gX.iloc[i]["id"])
        tcX = gX.iloc[i]["anchor_s"]
        if np.isnan(tcX):
            continue
        ax_raw = load_audio(xid)
        if ax_raw is None:
            continue
        ax = decimate(ax_raw)
        if len(ax) < SR:
            continue
        for j in js:
            if gY.iloc[j]["dur"] < min_dur:
                continue
            yid = str(gY.iloc[j]["id"])
            tcY = gY.iloc[j]["anchor_s"]
            if np.isnan(tcY):
                continue
            ay_raw = load_audio(yid)
            if ay_raw is None:
                continue
            ay = decimate(ay_raw)
            if len(ay) < SR:
                continue
            off, conf = corr_offset(ax, ay)
            if conf >= conf_thresh and off is not None:
                cons.append((tcY, tcX - tcY - off, conf))
    return cons


def joint_fit(cons, order, conf_min=30.0, dev_max=10.0):
    """Weighted joint fit of delta_k(t)=a_k*t+b_k for every non-reference camera.

    order[0] 是参考相机（delta=0）。cons[(i,j)] = [(t_j, d, conf), ...]，
    含义：在 j 的 TC 时刻 t_j 上，delta_j(t) - delta_i(t) = d
    （d = tc_i - tc_j - 实测offset，见 collect_constraints）。

    鲁棒方案：每个约束族先保留 conf>=conf_min 的，再以最密模式簇为中心保留
    dev_max 秒以内的（即使 >50% 为噪声假峰也不漂移），中心化后做 IRWLS 加权
    最小二乘，并将物理晶振漂移斜率限幅在 ±200 ppm 内。
    返回 {cam: (a, b)}（非参考相机）。
    """
    def clean(family):
        if not family:
            return []
        arr = np.array([[t, d, c] for t, d, c in family], dtype=np.float64)
        hi = arr[arr[:, 2] >= conf_min]
        if len(hi) < 3:
            hi = arr[arr[:, 2] >= max(15.0, conf_min * 0.5)]
        if len(hi) == 0:
            hi = arr
        mode_mask = _dense_mode_cluster(hi[:, 1], hi[:, 2], radius=min(3.5, dev_max))
        center = float(np.median(hi[mode_mask, 1])) if np.any(mode_mask) else float(np.median(hi[:, 1]))
        sel = hi[np.abs(hi[:, 1] - center) <= dev_max]
        if len(sel) == 0:
            return []
        return [(float(t), float(d), float(c)) for t, d, c in sel]

    idx = {c: k for k, c in enumerate(order)}
    n_unk = len(order) - 1               # 每个非参考相机 2 个未知数 (a_k, b_k)
    cleaned_entries = []
    all_ts = []
    for (i, j), cj in cons.items():
        ki, kj = idx[i], idx[j]
        for t, d, conf in clean(cj):
            cleaned_entries.append((ki, kj, t, d, conf))
            all_ts.append(t)
    out = {c: (0.0, 0.0) for c in order[1:]}
    if not cleaned_entries:
        return out

    t_ref = float(np.median(all_ts))
    rows = []
    for ki, kj, t, d, conf in cleaned_entries:
        tc = t - t_ref
        vec = [0.0] * (2 * n_unk)
        if kj > 0:
            vec[2 * (kj - 1)] += tc
            vec[2 * (kj - 1) + 1] += 1.0
        if ki > 0:
            vec[2 * (ki - 1)] -= tc
            vec[2 * (ki - 1) + 1] -= 1.0
        rows.append((vec, d, conf))

    X = np.array([r[0] for r in rows], dtype=np.float64)
    y = np.array([r[1] for r in rows], dtype=np.float64)
    confs = np.array([r[2] for r in rows], dtype=np.float64)
    w = np.clip(np.log10(1.0 + confs), 1.0, 8.0)
    params = np.linalg.lstsq(X * w[:, None], y * w, rcond=None)[0]
    for _ in range(8):
        res = y - X @ params
        s = max(0.05, float(np.median(np.abs(res))) * 1.4826 * 3.0)
        w2 = np.where(np.abs(res) < s, 1.0, 0.05) * w
        params = np.linalg.lstsq(X * w2[:, None], y * w2, rcond=None)[0]

    # Clamp unphysical crystal clock drift slopes (> ±200 ppm) and re-solve intercepts.
    clamped_a = np.zeros(n_unk, dtype=np.float64)
    any_clamped = False
    for k in range(n_unk):
        ak = float(params[2 * k])
        if abs(ak) > MAX_DRIFT_PPM:
            clamped_a[k] = float(np.clip(ak, -MAX_DRIFT_PPM, MAX_DRIFT_PPM))
            any_clamped = True
        else:
            clamped_a[k] = ak
    if any_clamped:
        # Subtract fixed slope contribution and re-solve intercepts only
        y_adj = y.copy()
        X_b = np.zeros((len(rows), n_unk), dtype=np.float64)
        for k in range(n_unk):
            y_adj -= X[:, 2 * k] * clamped_a[k]
            X_b[:, k] = X[:, 2 * k + 1]
        res = y - X @ params
        s = max(0.05, float(np.median(np.abs(res))) * 1.4826 * 3.0)
        w2 = np.where(np.abs(res) < s, 1.0, 0.05) * w
        b_centered = np.linalg.lstsq(X_b * w2[:, None], y_adj * w2, rcond=None)[0]
        for k, c in enumerate(order[1:]):
            ak = float(clamped_a[k])
            bk = float(b_centered[k] - ak * t_ref)
            out[c] = (ak, bk)
        return out

    for k, c in enumerate(order[1:], 1):
        ak = float(params[2 * (k - 1)])
        bk_centered = float(params[2 * (k - 1) + 1])
        out[c] = (ak, float(bk_centered - ak * t_ref))
    return out


def _refine_clip_worker(args):
    """Fine per-clip narrow-window GCC-PHAT alignment against overlapping reference clips."""
    clip_idx, clip_id, prior_pos, clip_dur, ref_specs, search_margin, conf_min = args
    ax_raw = load_audio(clip_id)
    if ax_raw is None:
        return (clip_idx, None, 0.0)
    ax = decimate(ax_raw)
    if len(ax) < 3 * SR:
        return (clip_idx, None, 0.0)
    clip_audio_dur = len(ax) / SR

    hits = []  # (measured_pos, conf, is_primary_ref)
    for ref_id, ref_pos, ref_dur, is_primary in ref_specs:
        ay_raw = load_audio(ref_id)
        if ay_raw is None:
            continue
        ay = decimate(ay_raw)
        if len(ay) < 3 * SR:
            continue
        ref_audio_dur = len(ay) / SR

        ov_lo = max(prior_pos, ref_pos)
        ov_hi = min(prior_pos + min(clip_dur, clip_audio_dur), ref_pos + min(ref_dur, ref_audio_dur))
        ov = ov_hi - ov_lo
        if ov < 3.0:
            continue

        # Probe center first; if long clip & quiet center, also try 25% and 75%
        probe_fracs = (0.5,) if ov < 40.0 else (0.5, 0.25, 0.75)
        best_for_ref = None
        for frac in probe_fracs:
            win = min(24.0, max(3.0, ov - 0.25))
            center = ov_lo + frac * ov
            seg_lo = max(ov_lo, min(ov_hi - win, center - 0.5 * win))
            s_c = max(0, int(round((seg_lo - prior_pos) * SR)))
            e_c = min(len(ax), s_c + int(round(win * SR)))
            if e_c - s_c < 3 * SR:
                continue
            s_r = max(0, int(round((seg_lo - search_margin - ref_pos) * SR)))
            e_r = min(len(ay), int(round((seg_lo + win + search_margin - ref_pos) * SR)))
            if e_r - s_r < 3 * SR:
                continue
            off, conf = gcc_phat_offset(ax[s_c:e_c], ay[s_r:e_r], sr=SR)
            if off is None:
                continue
            # gcc_phat_offset(a, b) = pos_a - pos_b
            # => (measured_pos + s_c/SR) - (ref_pos + s_r/SR) = off
            measured_pos = ref_pos + (s_r - s_c) / SR + off
            residual = abs(measured_pos - prior_pos)
            max_res = 2.5 if conf < 25.0 else 5.0
            if conf >= conf_min and residual <= max_res:
                if best_for_ref is None or conf > best_for_ref[1]:
                    best_for_ref = (measured_pos, float(conf), bool(is_primary))
                if conf >= 30.0:
                    break
        if best_for_ref is not None:
            hits.append(best_for_ref)

    if not hits:
        return (clip_idx, None, 0.0)

    # Prefer primary reference camera (Cam A) hits when available
    primary_hits = [h for h in hits if h[2]]
    pool_hits = primary_hits if primary_hits else hits
    pool_hits.sort(key=lambda h: -h[1])
    best_pos, best_conf, _ = pool_hits[0]
    agree = [h for h in pool_hits if abs(h[0] - best_pos) <= 0.035]
    final_pos = float(np.median([h[0] for h in agree]))
    return (clip_idx, final_pos, best_conf)


def refine_positions_per_clip(cams_pos, present, ref, nproc=8, search_margin=2.5, conf_min=16.0):
    """Per-clip narrow-window GCC-PHAT fine alignment on top of the global rod fit.

    Eliminates non-linear camera RTC jitter, start-of-record TC quantization, and
    battery-swap jumps (±50ms to ±400ms) so every overlapping camera clip locks to
    sub-frame (< 5ms) precision against the reference camera.
    """
    refined_cams = [ref]
    for cam in present:
        if cam == ref:
            continue
        g = cams_pos[cam].sort_values(["anchor_s", "clipn"]).reset_index(drop=True)
        priors = g["pos"].values.astype(np.float64)
        durs = g["dur"].values.astype(np.float64)
        ids = g["id"].astype(str).values

        # Pre-extract reference arrays for fast overlap lookup
        ref_tables = []
        for rcam in refined_cams:
            rg = cams_pos[rcam]
            ref_tables.append((
                rcam == ref,
                rg["id"].astype(str).values,
                rg["pos"].values.astype(np.float64),
                rg["dur"].values.astype(np.float64),
            ))

        tasks = []
        for idx in range(len(g)):
            p0 = priors[idx]
            p1 = p0 + durs[idx]
            if durs[idx] < 3.0:
                continue
            primary_specs = []
            peer_specs = []
            for is_primary, rids, rpos, rdur in ref_tables:
                ovs = np.minimum(p1, rpos + rdur) - np.maximum(p0, rpos)
                cand_js = np.where(ovs >= 3.0)[0]
                if cand_js.size == 0:
                    continue
                cand_js = cand_js[np.argsort(-ovs[cand_js])]
                target_list = primary_specs if is_primary else peer_specs
                for j in cand_js[:3]:
                    target_list.append((str(rids[j]), float(rpos[j]), float(rdur[j]), bool(is_primary)))
            specs = primary_specs[:3] if primary_specs else peer_specs[:2]
            if specs:
                tasks.append((idx, str(ids[idx]), float(p0), float(durs[idx]), specs, float(search_margin), float(conf_min)))

        measured = {}
        if tasks:
            if nproc > 1 and len(tasks) >= 4:
                with ThreadPoolExecutor(max_workers=nproc) as pool:
                    for idx, mpos, mconf in pool.map(_refine_clip_worker, tasks):
                        if mpos is not None:
                            measured[idx] = (mpos, mconf)
            else:
                for task in tasks:
                    idx, mpos, mconf = _refine_clip_worker(task)
                    if mpos is not None:
                        measured[idx] = (mpos, mconf)

        # Reject isolated single-clip spikes (> 0.6s jump from both verified neighbors within 600s)
        verified_idxs = sorted(measured.keys())
        residuals = {i: measured[i][0] - priors[i] for i in verified_idxs}
        clean_verified = []
        for pos_k, i in enumerate(verified_idxs):
            r_i = residuals[i]
            conf_i = measured[i][1]
            # Very high confidence (>= 35) is trusted directly (e.g. genuine battery-swap jump)
            if conf_i >= 35.0 or len(verified_idxs) < 3:
                clean_verified.append(i)
                continue
            neighbors = []
            if pos_k > 0 and abs(priors[i] - priors[verified_idxs[pos_k - 1]]) <= 600.0:
                neighbors.append(residuals[verified_idxs[pos_k - 1]])
            if pos_k + 1 < len(verified_idxs) and abs(priors[verified_idxs[pos_k + 1]] - priors[i]) <= 600.0:
                neighbors.append(residuals[verified_idxs[pos_k + 1]])
            if len(neighbors) == 2 and abs(neighbors[0] - neighbors[1]) <= 0.25:
                if abs(r_i - 0.5 * (neighbors[0] + neighbors[1])) > 0.6:
                    continue
            clean_verified.append(i)

        # Apply verified positions + smooth residual interpolation for solo/silent clips
        new_pos = priors.copy()
        ver_set = set(clean_verified)
        for i in clean_verified:
            new_pos[i] = measured[i][0]

        if clean_verified:
            v_arr = np.array(clean_verified, dtype=int)
            v_times = priors[v_arr]
            v_res = np.array([residuals[i] for i in clean_verified], dtype=np.float64)
            for idx in range(len(g)):
                if idx in ver_set:
                    continue
                t = priors[idx]
                k = int(np.searchsorted(v_times, t))
                left_ok = k > 0 and (t - v_times[k - 1]) <= 1800.0
                right_ok = k < len(v_times) and (v_times[k] - t) <= 1800.0
                if left_ok and right_ok:
                    span = v_times[k] - v_times[k - 1]
                    alpha = (t - v_times[k - 1]) / span if span > 1e-6 else 0.5
                    r_interp = (1.0 - alpha) * v_res[k - 1] + alpha * v_res[k]
                    new_pos[idx] = t + float(np.clip(r_interp, -2.5, 2.5))
                elif left_ok:
                    new_pos[idx] = t + float(np.clip(v_res[k - 1], -2.5, 2.5))
                elif right_ok:
                    new_pos[idx] = t + float(np.clip(v_res[k], -2.5, 2.5))

        # Preserve strict non-overlap on each camera track (avoid pushing/truncating clips)
        for idx in range(1, len(new_pos)):
            min_start = new_pos[idx - 1] + durs[idx - 1]
            if new_pos[idx] < min_start:
                # Only tiny boundary touches happen after accurate alignment
                new_pos[idx] = min_start

        g = g.copy()
        g["pos"] = new_pos
        cams_pos[cam] = g
        refined_cams.append(cam)

        if clean_verified:
            res_ms = np.array([abs(residuals[i]) * 1000.0 for i in clean_verified])
            print(
                f"  逐段声波精修 {cam}: {len(clean_verified)}/{len(g)} 段锁定 "
                f"(中位修正 {float(np.median(res_ms)):.1f}ms, 最大 {float(np.max(res_ms)):.1f}ms)",
                flush=True,
            )
    return cams_pos

# ---------------------------------------------------------------- main
def run_day(day, order=None):
    order = order or cfg.cam_list
    df = load_data()
    cams = {}
    for c in order:
        g = build_blocks(df, day, c)
        if len(g) > 0:
            cams[c] = g
    counts = " ".join(f"{c}={len(cams[c])}" for c in cams)
    print(f"\n===== {day} ===== 片段数: {counts}")
    for c, g in cams.items():
        label = "TC/本地锚点"
        print(f"  {c}: {label} {g['anchor_s'].min():.1f} -> {g['anchor_s'].max():.1f}s")

    # priors from TC start values: use FIRST NORMAL-LENGTH clip per cam.
    # (Some days have a stray <1s leftover clip from a previous day whose TC
    # is far off; using it poisons the candidate window, so skip dur<5s.)
    def first_valid(g):
        g2 = g[g["dur"] >= 5.0]
        return g2["anchor_s"].iloc[0] if len(g2) else g["anchor_s"].iloc[0]
    t0 = {c: first_valid(cams[c]) for c in cams}
    present = list(cams)
    ref = order[0] if order[0] in cams else present[0]
    pairs = [(present[i], present[j])
             for i in range(len(present)) for j in range(i + 1, len(present))]
    print(f"  参考相机: {ref}  " + "  ".join(
        f"时间先验 {j}-{i}={t0[j] - t0[i]:.2f}s" for i, j in pairs))

    def pair_candidates(pair):
        left, right = cams[pair[0]], cams[pair[1]]
        if left["tc_s"].notna().all() and right["tc_s"].notna().all():
            prior_delta = discover_tc_prior(left, right, t0[pair[1]] - t0[pair[0]])
            if abs(prior_delta - (t0[pair[1]] - t0[pair[0]])) > 60.0:
                print(
                    f"  多假设先验纠偏 {pair[1]}-{pair[0]}: 首片差 {t0[pair[1]] - t0[pair[0]]:+.1f}s -> 实测先验 {prior_delta:+.1f}s",
                    flush=True,
                )
            return make_candidates(left, right, prior_delta, CAND_MARGIN)
        return make_ordinal_candidates(left, right)

    cands = {p: pair_candidates(p) for p in pairs}
    print("  候选数:", " ".join(f"{j}-{i}={len(v)}" for (i, j), v in cands.items()))

    cons = {p: collect_constraints(cams[p[0]], cams[p[1]], cands[p]) for p in pairs}
    print("  约束(高置信):", " ".join(
        f"{j}-{i}={len(v)}" for (i, j), v in cons.items()))

    fit = joint_fit(cons, present)
    print("  拟合:", "  ".join(
        f"delta_{c}(t)={a:.6f}*t+{b:.3f}s" for c, (a, b) in fit.items()))

    # Global rod prior positions
    cams_pos = {}
    for cam, g in cams.items():
        t = g["anchor_s"].values
        if cam == ref:
            pos = t
        else:
            a, b = fit[cam]
            pos = t + a * t + b
        g = g.copy(); g["pos"] = pos
        cams_pos[cam] = g

    # Fine per-clip narrow-window GCC-PHAT alignment (eliminates ±50–400ms camera RTC jitter)
    cams_pos = refine_positions_per_clip(cams_pos, present, ref)

    out = [cams_pos[cam] for cam in present]
    return pd.concat(out), (cons, fit)

if __name__ == "__main__":
    day = sys.argv[1]
    res, info = run_day(day)
    res.to_csv(f"{WORK}/positions_{day}.tsv", sep="\t", index=False)
    print(f"\n保存 {WORK}/positions_{day}.tsv  ({len(res)} 片段)")
    print(res[["cam", "clipn", "file", "dur", "tc_s", "pos"]].head(10).to_string(index=False))
