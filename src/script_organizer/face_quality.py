from __future__ import annotations

import functools
from pathlib import Path
from typing import Any

BLUR_SHARPNESS_THRESHOLD = 18.0
INDEX_BLUR_DROP_THRESHOLD = 14.0
EYE_OPEN_THRESHOLD = 0.48
ADAFACE_MIN_QUALITY_NORM = 14.0
ADAFACE_CORE_QUALITY_NORM = 15.5


def compute_centered_portrait_crop(img_w: int, img_h: int, bbox: Any) -> tuple[int, int, int, int, bool]:
    """Compute a readable face-centered portrait crop (never a narrow strip) and detect edge clipping."""
    if img_w <= 0 or img_h <= 0 or not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
        return 0, 0, max(0, img_w), max(0, img_h), True
    try:
        x, y, bw, bh = (float(v) for v in bbox[:4])
    except (TypeError, ValueError):
        return 0, 0, max(0, img_w), max(0, img_h), True

    base = max(bw, bh)
    want_x = base * 0.48
    want_top = base * 0.48
    want_bottom = base * 0.58

    avail_left = max(0.0, x)
    avail_right = max(0.0, img_w - (x + bw))
    eff_x = min(want_x, avail_left, avail_right)
    edge_clipped = bool(
        x <= 6.0
        or y <= 6.0
        or (x + bw) >= img_w - 6.0
        or (y + bh) >= img_h - 6.0
        or (want_x > 0 and eff_x < want_x * 0.45)
    )

    target_w = min(float(img_w), bw + 2.0 * want_x)
    cx = x + bw * 0.5
    left_f = cx - target_w * 0.5
    right_f = cx + target_w * 0.5
    if left_f < 0.0:
        right_f = min(float(img_w), right_f - left_f)
        left_f = 0.0
    if right_f > float(img_w):
        left_f = max(0.0, left_f - (right_f - float(img_w)))
        right_f = float(img_w)

    left = max(0, int(round(left_f)))
    right = min(img_w, int(round(right_f)))
    top = max(0, int(round(y - want_top)))
    bottom = min(img_h, int(round(y + bh + want_bottom)))

    crop_w = max(1, right - left)
    max_h = max(int(round(bh)), int(round(crop_w / 0.72)))
    if (bottom - top) > max_h:
        cy = y + bh * 0.5
        top_f = cy - max_h * 0.5
        bottom_f = cy + max_h * 0.5
        if top_f < 0.0:
            bottom_f = min(float(img_h), bottom_f - top_f)
            top_f = 0.0
        if bottom_f > float(img_h):
            top_f = max(0.0, top_f - (bottom_f - float(img_h)))
            bottom_f = float(img_h)
        top = max(0, int(round(top_f)))
        bottom = min(img_h, int(round(bottom_f)))

    return left, top, right, bottom, edge_clipped


def eye_open_score(image: Any, landmarks: Any) -> float | None:
    """Estimate eye openness [0.0..1.0] from YuNet eye landmarks and Sobel gradients."""
    if image is None or getattr(image, "size", 0) == 0:
        return None
    if not isinstance(landmarks, (list, tuple)) or len(landmarks) < 4:
        return None
    try:
        import cv2  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]

        re_x, re_y = float(landmarks[0]), float(landmarks[1])
        le_x, le_y = float(landmarks[2]), float(landmarks[3])
    except Exception:
        return None

    h, w = image.shape[:2]
    eye_dx = max(8.0, abs(le_x - re_x))
    rx = int(max(4, eye_dx * 0.24))
    ry = int(max(3, eye_dx * 0.16))

    scores: list[float] = []
    for cx, cy in ((re_x, re_y), (le_x, le_y)):
        x1 = max(0, int(cx - rx))
        x2 = min(w, int(cx + rx))
        y1 = max(0, int(cy - ry))
        y2 = min(h, int(cy + ry))
        if x2 - x1 < 4 or y2 - y1 < 3:
            continue
        patch = image[y1:y2, x1:x2]
        if patch is None or getattr(patch, "size", 0) == 0:
            continue
        gray = cv2.cvtColor(cv2.resize(patch, (32, 20), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY).astype(
            np.float32
        )
        gx = float(np.mean(np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3))))
        gy = float(np.mean(np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3))))
        ratio = gx / max(1.0, gy)
        s = 0.60 * min(1.0, gx / 15.0) + 0.40 * min(1.0, max(0.0, (ratio - 0.25) / 0.40))
        scores.append(max(0.0, min(1.0, s)))

    if not scores:
        return None
    return round(min(scores), 4)


def face_frontal_score(landmarks: Any, bbox: Any = None) -> float:
    """Estimate upright frontal-ness [0.0..1.0] from YuNet 5-point landmarks."""
    if not isinstance(landmarks, (list, tuple)) or len(landmarks) < 10:
        return 0.5
    try:
        re_x, re_y = float(landmarks[0]), float(landmarks[1])
        le_x, le_y = float(landmarks[2]), float(landmarks[3])
        nose_x, nose_y = float(landmarks[4]), float(landmarks[5])
        rm_x, rm_y = float(landmarks[6]), float(landmarks[7])
        lm_x, lm_y = float(landmarks[8]), float(landmarks[9])
    except (TypeError, ValueError):
        return 0.5

    left_eye_x = min(re_x, le_x)
    right_eye_x = max(re_x, le_x)
    eye_dx = max(1e-3, right_eye_x - left_eye_x)

    if nose_x < left_eye_x or nose_x > right_eye_x:
        out = max(left_eye_x - nose_x, nose_x - right_eye_x) / eye_dx
        yaw_score = max(0.0, 0.25 - out * 0.45)
    else:
        d_l = nose_x - left_eye_x
        d_r = right_eye_x - nose_x
        lr_ratio = min(d_l, d_r) / max(1e-3, max(d_l, d_r))
        yaw_score = 0.25 + 0.75 * lr_ratio

    span_score = 0.6
    bh = 0.0
    by = 0.0
    if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
        try:
            by = float(bbox[1])
            bw = float(bbox[2])
            bh = float(bbox[3])
            if bw > 1.0:
                span_ratio = eye_dx / bw
                span_score = min(1.0, max(0.0, (span_ratio - 0.14) / 0.24))
        except (TypeError, ValueError):
            span_score = 0.6
            bh = 0.0

    m_left = min(rm_x, lm_x)
    m_right = max(rm_x, lm_x)
    mouth_mid_x = 0.5 * (m_left + m_right)
    mouth_span = max(1e-3, m_right - m_left)
    mouth_off = abs(nose_x - mouth_mid_x) / max(eye_dx, mouth_span)
    mouth_sym = max(0.0, 1.0 - mouth_off * 1.4)

    roll = abs(le_y - re_y) / eye_dx
    roll_score = max(0.0, 1.0 - max(0.0, roll - 0.10) * 1.8)

    eye_y = 0.5 * (re_y + le_y)
    mouth_y = 0.5 * (rm_y + lm_y)
    face_v = max(1e-3, mouth_y - eye_y)
    nose_v = (nose_y - eye_y) / face_v
    nose_v_score = max(0.0, 1.0 - max(0.0, abs(nose_v - 0.55) - 0.05) * 4.5)
    if bh > 1.0:
        eye_in_box_y = (eye_y - by) / bh
        down_pen = max(0.0, eye_in_box_y - 0.42) * 8.0
        up_pen = max(0.0, 0.30 - eye_in_box_y) * 5.0
        eye_pos_score = max(0.0, 1.0 - down_pen - up_pen)
        pitch_score = 0.55 * nose_v_score + 0.45 * eye_pos_score
    else:
        pitch_score = nose_v_score

    raw = 0.40 * yaw_score + 0.18 * span_score + 0.12 * mouth_sym + 0.08 * roll_score + 0.22 * pitch_score
    score = raw * (0.55 + 0.45 * min(yaw_score, pitch_score))
    return round(max(0.0, min(1.0, score)), 4)


def face_image_metrics(
    image: Any,
    bbox: Any = None,
    *,
    landmarks: Any = None,
    wide_crop: bool = False,
) -> dict[str, Any]:
    """Measure sharpness, monochrome/colorfulness, and eye openness on a face ROI."""
    if image is None or getattr(image, "size", 0) == 0:
        return {}
    try:
        import cv2  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]

        h, w = image.shape[:2]
        if h < 8 or w < 8:
            return {}

        roi = None
        if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
            try:
                bx, by, bw, bh = (float(v) for v in bbox[:4])
                if bw >= 8.0 and bh >= 8.0:
                    x1 = max(0, min(w - 1, int(bx)))
                    y1 = max(0, min(h - 1, int(by)))
                    x2 = max(x1 + 1, min(w, int(bx + bw)))
                    y2 = max(y1 + 1, min(h, int(by + bh)))
                    roi = image[y1:y2, x1:x2]
            except (TypeError, ValueError):
                roi = None

        if roi is None or getattr(roi, "size", 0) == 0:
            if wide_crop:
                x1 = max(0, int(w * 0.28))
                y1 = max(0, int(h * 0.22))
                x2 = min(w, max(x1 + 1, int(w * 0.72)))
                y2 = min(h, max(y1 + 1, int(h * 0.62)))
            else:
                x1 = max(0, int(w * 0.15))
                y1 = max(0, int(h * 0.15))
                x2 = min(w, max(x1 + 1, int(w * 0.85)))
                y2 = min(h, max(y1 + 1, int(h * 0.85)))
            roi = image[y1:y2, x1:x2]

        if roi is None or getattr(roi, "size", 0) == 0:
            return {}

        rh, rw = roi.shape[:2]
        max_dim = max(rh, rw)
        if max_dim > 96:
            scale = 96.0 / float(max_dim)
            resized = cv2.resize(
                roi,
                (max(8, int(round(rw * scale))), max(8, int(round(rh * scale)))),
                interpolation=cv2.INTER_AREA,
            )
        else:
            resized = roi
        gray = cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY)
        full_sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        gh, gw = gray.shape[:2]
        if gh >= 24 and gw >= 24:
            # Measure inner facial-feature zone so a sharp foreground shoulder/collar in an OTS shot
            # cannot mask an out-of-focus background face behind it.
            iy1, iy2 = int(gh * 0.18), max(int(gh * 0.18) + 8, int(gh * 0.82))
            ix1, ix2 = int(gw * 0.18), max(int(gw * 0.18) + 8, int(gw * 0.82))
            inner_sharpness = float(cv2.Laplacian(gray[iy1:iy2, ix1:ix2], cv2.CV_64F).var())
            sharpness = round(min(full_sharpness, inner_sharpness), 2)
        else:
            sharpness = round(full_sharpness, 2)
        is_blurry = bool(sharpness < BLUR_SHARPNESS_THRESHOLD)

        lab = cv2.cvtColor(resized, cv2.COLOR_BGR2LAB).astype(np.float32)
        a = lab[:, :, 1] - 128.0
        b = lab[:, :, 2] - 128.0
        chroma_mean = round(float(np.mean(np.hypot(a, b))), 3)
        chroma_std = round(float(np.std(a) + np.std(b)), 3)

        hsv = cv2.cvtColor(resized, cv2.COLOR_BGR2HSV)
        hsv_s_p75 = round(float(np.percentile(hsv[:, :, 1], 75)), 2)

        is_monochrome = bool(
            (chroma_mean < 3.8 and chroma_std < 2.6)
            or (chroma_mean < 4.5 and chroma_std < 2.1 and hsv_s_p75 < 32.0)
        )
        result: dict[str, Any] = {
            "sharpness": sharpness,
            "is_blurry": is_blurry,
            "chroma_mean": chroma_mean,
            "chroma_std": chroma_std,
            "hsv_s_p75": hsv_s_p75,
            "is_monochrome": is_monochrome,
        }
        if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
            try:
                min_side = min(float(bbox[2]), float(bbox[3]))
                if min_side > 0:
                    result["min_face_side"] = round(min_side, 1)
            except (TypeError, ValueError):
                pass
        if landmarks is not None:
            eye_val = eye_open_score(image, landmarks)
            if eye_val is not None:
                result["eye_open_score"] = eye_val
                result["is_eyes_closed"] = bool(eye_val < EYE_OPEN_THRESHOLD)
        if bbox is None and (min(w, h) / max(1, max(w, h))) < 0.68:
            result["edge_clipped"] = True
        return result
    except Exception:
        return {}


@functools.lru_cache(maxsize=4096)
def _cached_crop_metrics_keyed(path_str: str, mtime_ns: int, size: int, wide_crop: bool) -> dict[str, Any]:
    try:
        import cv2  # type: ignore[import-not-found]

        img = cv2.imread(path_str)
        if img is None or getattr(img, "size", 0) == 0:
            return {}
        return face_image_metrics(img, wide_crop=wide_crop)
    except Exception:
        return {}


def cached_crop_metrics(path_str: str) -> dict[str, Any]:
    """Fast LRU-cached image quality metrics for a stored face crop."""
    raw = str(path_str or "").strip()
    if not raw:
        return {}
    path = Path(raw).expanduser()
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        st = path.stat()
        return dict(_cached_crop_metrics_keyed(str(path), st.st_mtime_ns, st.st_size, path.name.startswith("hs-")))
    except OSError:
        return {}


@functools.lru_cache(maxsize=2048)
def _cached_frame_eye_keyed(
    path_str: str,
    mtime_ns: int,
    size: int,
    bbox_key: tuple[int, ...],
    lm_key: tuple[int, ...],
) -> dict[str, Any]:
    try:
        import cv2  # type: ignore[import-not-found]

        img = cv2.imread(path_str)
        if img is None or getattr(img, "size", 0) == 0:
            return {}
        h, w = img.shape[:2]
        out: dict[str, Any] = {"frame_width": w, "frame_height": h}
        if len(bbox_key) >= 4:
            _, _, _, _, clipped = compute_centered_portrait_crop(w, h, list(bbox_key))
            out["edge_clipped"] = clipped
        if len(lm_key) >= 4:
            eye_val = eye_open_score(img, list(lm_key))
            if eye_val is not None:
                out["eye_open_score"] = eye_val
                out["is_eyes_closed"] = bool(eye_val < EYE_OPEN_THRESHOLD)
        return out
    except Exception:
        return {}


def cached_frame_eye_metrics(source_frame_path: str, bbox: Any, landmarks: Any) -> dict[str, Any]:
    """Fast LRU-cached eye-openness & edge-clipping check on the source frame."""
    raw = str(source_frame_path or "").strip()
    if not raw:
        return {}
    path = Path(raw).expanduser()
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        st = path.stat()
        bbox_key = tuple(int(round(float(v))) for v in bbox[:4]) if isinstance(bbox, (list, tuple)) and len(bbox) >= 4 else ()
        lm_key = tuple(int(round(float(v))) for v in landmarks[:4]) if isinstance(landmarks, (list, tuple)) and len(landmarks) >= 4 else ()
        if not bbox_key and not lm_key:
            return {}
        return dict(_cached_frame_eye_keyed(str(path), st.st_mtime_ns, st.st_size, bbox_key, lm_key))
    except (OSError, TypeError, ValueError):
        return {}


def detect_occluded_faces(detections: list[dict[str, Any]]) -> None:
    """Flag overlapping multi-face detections in the same frame as occluded."""
    n = len(detections)
    if n < 2:
        return
    boxes: list[tuple[float, float, float, float, float] | None] = []
    for det in detections:
        bb = det.get("bbox")
        if isinstance(bb, (list, tuple)) and len(bb) >= 4:
            try:
                x, y, w, h = (float(v) for v in bb[:4])
                boxes.append((x, y, x + max(0.0, w), y + max(0.0, h), max(1.0, w * h)))
                continue
            except (TypeError, ValueError):
                pass
        boxes.append(None)

    for i in range(n):
        bi = boxes[i]
        if bi is None:
            continue
        for j in range(i + 1, n):
            bj = boxes[j]
            if bj is None:
                continue
            ix1 = max(bi[0], bj[0])
            iy1 = max(bi[1], bj[1])
            ix2 = min(bi[2], bj[2])
            iy2 = min(bi[3], bj[3])
            iw = max(0.0, ix2 - ix1)
            ih = max(0.0, iy2 - iy1)
            inter = iw * ih
            if inter <= 0.0:
                continue
            union = max(1.0, bi[4] + bj[4] - inter)
            iou = inter / union
            min_cover = inter / min(bi[4], bj[4])
            if iou >= 0.18 or min_cover >= 0.32:
                detections[i]["is_occluded"] = True
                detections[j]["is_occluded"] = True


def face_observation_rank(
    metadata: dict[str, Any],
    confidence: float,
    duration: float = 0.0,
    *,
    prefer_crop: bool = False,
) -> tuple[int, int, int, int, int, float, float]:
    """Rank face observations so crisp, unoccluded, unclipped, open-eyed upright frontal faces win."""
    has_crop = 1 if (not prefer_crop or str(metadata.get("face_crop_path", "") or "").strip()) else 0
    not_occluded = 0 if bool(metadata.get("is_occluded")) else 1

    bbox = metadata.get("bbox")
    non_edge = 0 if bool(metadata.get("edge_clipped")) else 1
    size_score = 0.5
    if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
        try:
            bx, by, bw, bh = (float(v) for v in bbox[:4])
            if non_edge:
                non_edge = 1 if (bx > 6.0 and by > 6.0 and min(bw, bh) >= 44.0) else 0
            fw = metadata.get("frame_width")
            fh = metadata.get("frame_height")
            if non_edge and isinstance(fw, (int, float)) and fw > 0 and isinstance(fh, (int, float)) and fh > 0:
                if bx + bw >= float(fw) - 6.0 or by + bh >= float(fh) - 6.0:
                    non_edge = 0
            size_score = min(1.0, max(0.0, min(bw, bh) / 72.0))
        except (TypeError, ValueError):
            size_score = 0.5

    raw_sharp = metadata.get("sharpness")
    sharpness = float(raw_sharp) if isinstance(raw_sharp, (int, float)) else None
    raw_qnorm = metadata.get("quality_norm")
    qnorm = float(raw_qnorm) if isinstance(raw_qnorm, (int, float)) else None
    if qnorm is not None:
        not_blurry = 0 if qnorm < ADAFACE_MIN_QUALITY_NORM else 1
        norm_score = min(1.0, max(0.0, (qnorm - 11.0) / 11.0))
    else:
        not_blurry = 0 if ((sharpness is not None and sharpness < BLUR_SHARPNESS_THRESHOLD) or bool(metadata.get("is_blurry"))) else 1
        norm_score = 0.50

    raw_eye = metadata.get("eye_open_score")
    eye_val = float(raw_eye) if isinstance(raw_eye, (int, float)) else None
    eyes_open = 0 if ((eye_val is not None and eye_val < EYE_OPEN_THRESHOLD) or bool(metadata.get("is_eyes_closed"))) else 1
    eye_score = max(0.0, min(1.0, eye_val)) if eye_val is not None else 0.60

    landmarks = metadata.get("landmarks")
    if isinstance(landmarks, (list, tuple)) and len(landmarks) >= 10:
        frontal = face_frontal_score(landmarks, bbox)
    else:
        raw_frontal = metadata.get("frontal_score")
        frontal = max(0.0, min(1.0, float(raw_frontal))) if isinstance(raw_frontal, (int, float)) else 0.5

    sharp_score = min(1.0, max(0.0, sharpness) / 55.0) if sharpness is not None else 0.40
    conf = max(0.0, min(1.0, float(confidence or 0.0)))
    if qnorm is not None:
        composite = 0.32 * frontal + 0.24 * norm_score + 0.18 * eye_score + 0.10 * sharp_score + 0.06 * size_score + 0.10 * conf
    else:
        composite = 0.42 * frontal + 0.20 * eye_score + 0.18 * sharp_score + 0.08 * size_score + 0.12 * conf

    return (
        has_crop,
        not_occluded,
        non_edge,
        not_blurry,
        eyes_open,
        round(composite, 5),
        round(max(0.0, float(duration or 0.0)), 3),
    )


def is_blurry_observation_meta(metadata: dict[str, Any], *, use_crop_cache: bool = False) -> bool:
    """Return True when an observation is flagged blurry or below AdaFace/sharpness threshold."""
    if not isinstance(metadata, dict):
        return False
    raw_qnorm = metadata.get("quality_norm")
    if isinstance(raw_qnorm, (int, float)) and float(raw_qnorm) < ADAFACE_MIN_QUALITY_NORM:
        return True
    if isinstance(metadata.get("is_blurry"), bool):
        return bool(metadata["is_blurry"])
    raw_sharp = metadata.get("sharpness")
    if isinstance(raw_sharp, (int, float)):
        return float(raw_sharp) < BLUR_SHARPNESS_THRESHOLD
    if use_crop_cache:
        crop = str(metadata.get("face_crop_path", "") or "").strip()
        if crop:
            metrics = cached_crop_metrics(crop)
            if isinstance(metrics.get("is_blurry"), bool):
                return bool(metrics["is_blurry"])
            crop_sharp = metrics.get("sharpness")
            if isinstance(crop_sharp, (int, float)):
                return float(crop_sharp) < BLUR_SHARPNESS_THRESHOLD
    return False


def identity_quality_flags(observations_meta: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate frontal_score, quality_norm, resolution, monochrome, static-prop, and blur flags across observations."""
    frontal_scores: list[float] = []
    quality_norms: list[float] = []
    chroma_means: list[float] = []
    hsv_s_values: list[float] = []
    face_sizes: list[float] = []
    mono_measured = 0
    mono_true = 0
    blur_measured = 0
    blur_true = 0
    sharp_unclipped = 0
    eyes_measured = 0
    eyes_closed = 0

    for meta in observations_meta:
        if not isinstance(meta, dict):
            continue
        if isinstance(meta.get("landmarks"), (list, tuple)) and len(meta["landmarks"]) >= 10:
            frontal_scores.append(face_frontal_score(meta.get("landmarks"), meta.get("bbox")))
        else:
            raw_frontal = meta.get("frontal_score")
            if isinstance(raw_frontal, (int, float)):
                frontal_scores.append(max(0.0, min(1.0, float(raw_frontal))))

        raw_qnorm = meta.get("quality_norm")
        if isinstance(raw_qnorm, (int, float)):
            quality_norms.append(float(raw_qnorm))

        raw_chroma = meta.get("chroma_mean")
        if isinstance(raw_chroma, (int, float)):
            chroma_means.append(float(raw_chroma))

        raw_hsv_s = meta.get("hsv_s_p75")
        if isinstance(raw_hsv_s, (int, float)):
            hsv_s_values.append(float(raw_hsv_s))

        bbox = meta.get("bbox")
        if isinstance(bbox, (list, tuple)) and len(bbox) >= 4:
            try:
                side = min(float(bbox[2]), float(bbox[3]))
                if side > 0:
                    face_sizes.append(side)
            except (TypeError, ValueError):
                pass
        elif isinstance(meta.get("min_face_side"), (int, float)) and float(meta["min_face_side"]) > 0:
            face_sizes.append(float(meta["min_face_side"]))

        if isinstance(meta.get("is_monochrome"), bool):
            mono_measured += 1
            if meta["is_monochrome"]:
                mono_true += 1

        if isinstance(meta.get("is_eyes_closed"), bool):
            eyes_measured += 1
            if meta["is_eyes_closed"]:
                eyes_closed += 1

        obs_blur: bool | None = None
        if isinstance(raw_qnorm, (int, float)) and float(raw_qnorm) < ADAFACE_MIN_QUALITY_NORM:
            obs_blur = True
        elif isinstance(meta.get("sharpness"), (int, float)):
            obs_blur = bool(float(meta["sharpness"]) < BLUR_SHARPNESS_THRESHOLD or meta.get("is_blurry") is True)
        elif isinstance(meta.get("is_blurry"), bool):
            obs_blur = bool(meta["is_blurry"])
        if obs_blur is not None:
            blur_measured += 1
            if obs_blur:
                blur_true += 1
            elif not bool(meta.get("edge_clipped")):
                sharp_unclipped += 1

    best_frontal = round(max(frontal_scores), 3) if frontal_scores else None
    best_qnorm = round(max(quality_norms), 2) if quality_norms else None
    best_size = round(max(face_sizes), 1) if face_sizes else None
    median_qnorm = sorted(quality_norms)[len(quality_norms) // 2] if quality_norms else None
    median_chroma = sorted(chroma_means)[len(chroma_means) // 2] if chroma_means else None
    median_hsv_s = sorted(hsv_s_values)[len(hsv_s_values) // 2] if hsv_s_values else None
    # Printed illustrations, posters, and wall paintings produce out-of-distribution
    # hyper-large ArcFace norms (>= 26.5 vs real camera actors 15-24.5) and high ink chroma.
    is_static_prop = bool(
        (
            len(quality_norms) >= 3
            and median_qnorm is not None
            and (
                median_qnorm >= 26.5
                or (median_qnorm >= 25.5 and median_chroma is not None and median_chroma >= 9.0)
            )
        )
        or (len(quality_norms) >= 1 and median_qnorm is not None and median_qnorm >= 27.5)
        or (
            median_hsv_s is not None
            and median_hsv_s >= 135.0
            and median_chroma is not None
            and median_chroma >= 24.0
        )
    )
    return {
        "frontal_score": best_frontal,
        "quality_norm": best_qnorm,
        "best_face_size": best_size,
        "is_low_res": bool(best_size is not None and best_size < 36.0),
        "is_monochrome": bool(mono_measured >= 1 and (mono_true / mono_measured) >= 0.6),
        "is_static_prop": is_static_prop,
        "is_blurry": bool(
            blur_measured >= 1
            and (
                blur_true == blur_measured
                or ((blur_true / blur_measured) >= 0.75 and sharp_unclipped == 0)
            )
        ),
        "is_profile_only": bool(best_frontal is not None and best_frontal < 0.48),
        "is_eyes_closed": bool(eyes_measured >= 1 and eyes_closed == eyes_measured),
    }


__all__ = [
    "ADAFACE_CORE_QUALITY_NORM",
    "ADAFACE_MIN_QUALITY_NORM",
    "BLUR_SHARPNESS_THRESHOLD",
    "EYE_OPEN_THRESHOLD",
    "INDEX_BLUR_DROP_THRESHOLD",
    "cached_crop_metrics",
    "cached_frame_eye_metrics",
    "compute_centered_portrait_crop",
    "detect_occluded_faces",
    "eye_open_score",
    "face_frontal_score",
    "face_image_metrics",
    "face_observation_rank",
    "identity_quality_flags",
    "is_blurry_observation_meta",
]
