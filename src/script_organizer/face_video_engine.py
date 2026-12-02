from __future__ import annotations

import math
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable

from .face_quality import (
    ADAFACE_CORE_QUALITY_NORM,
    ADAFACE_MIN_QUALITY_NORM,
    face_observation_rank,
)
from .perception_index import _default_extract_frames

ARCFACE_112_DST: tuple[tuple[float, float], ...] = (
    (38.2946, 51.6963),
    (73.5318, 51.5014),
    (56.0252, 71.7366),
    (41.5493, 92.3655),
    (70.7299, 92.2041),
)


def _normalize(values: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in values))
    if norm <= 1e-12:
        return []
    return [v / norm for v in values]


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or len(a) != len(b):
        return -1.0
    return float(sum(x * y for x, y in zip(a, b)))


def _centroid(vectors: list[list[float]], weights: list[float] | None = None) -> list[float]:
    if not vectors:
        return []
    width = len(vectors[0])
    if width <= 0 or any(len(v) != width for v in vectors):
        return []
    if weights is None or len(weights) != len(vectors):
        w_list = [1.0] * len(vectors)
    else:
        w_list = [max(0.0, float(w)) for w in weights]
    if sum(w_list) <= 1e-12:
        w_list = [1.0] * len(vectors)
    acc = [0.0] * width
    for vec, w in zip(vectors, w_list):
        for i, val in enumerate(vec):
            acc[i] += val * w
    return _normalize(acc)


def align_face_112(image: Any, landmarks: Any) -> Any:
    """Align a detected face to the standard 112x112 ArcFace/AdaFace 5-point template."""
    if image is None or getattr(image, "size", 0) == 0:
        return None
    if not isinstance(landmarks, (list, tuple)) or len(landmarks) < 10:
        return None
    try:
        import cv2  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]

        src = np.array(landmarks[:10], dtype=np.float32).reshape(5, 2)
        dst = np.array(ARCFACE_112_DST, dtype=np.float32)
        matrix, _ = cv2.estimateAffinePartial2D(src, dst, method=cv2.LMEDS)
        if matrix is None:
            return None
        return cv2.warpAffine(image, matrix, (112, 112), flags=cv2.INTER_LINEAR, borderValue=0.0)
    except Exception:
        return None


def _ort_session(model_path: str | Path) -> Any | None:
    """Create an ONNX Runtime session (preferring CoreML on Apple Silicon) when installed."""
    try:
        import onnxruntime as ort  # type: ignore[import-not-found]
    except Exception:
        return None
    available = set(ort.get_available_providers() or [])
    providers: list[Any] = []
    if "CoreMLExecutionProvider" in available:
        providers.append("CoreMLExecutionProvider")
    if "CPUExecutionProvider" in available:
        providers.append("CPUExecutionProvider")
    if not providers:
        return None
    try:
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        return ort.InferenceSession(str(model_path), sess_options=opts, providers=providers)
    except Exception:
        try:
            opts = ort.SessionOptions()
            opts.log_severity_level = 3
            return ort.InferenceSession(str(model_path), sess_options=opts, providers=["CPUExecutionProvider"])
        except Exception:
            return None


class SCRFDDetector:
    """Drop-in YuNet-compatible wrapper for InsightFace SCRFD-10G ONNX (5-point landmarks).

    Uses ONNX Runtime (CoreML/CPU) when available and falls back to OpenCV DNN
    so it works reliably inside the bundled desktop Python runtime.
    Returns ``(1, Nx15 float32)`` matching ``cv2.FaceDetectorYN.detect``:
    ``[x, y, w, h, re_x, re_y, le_x, le_y, nose_x, nose_y, rm_x, rm_y, lm_x, lm_y, score]``.
    """

    def __init__(
        self,
        model_path: str | Path,
        *,
        input_size: tuple[int, int] = (640, 640),
        score_threshold: float = 0.56,
        nms_threshold: float = 0.40,
    ) -> None:
        import cv2  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]

        self.cv = cv2
        self.np = np
        self.input_size = (int(input_size[0]), int(input_size[1]))
        self.score_threshold = float(score_threshold)
        self.nms_threshold = float(nms_threshold)
        self._anchor_cache: dict[tuple[int, int, int], Any] = {}
        self._ort = _ort_session(model_path)
        self._ort_input = self._ort.get_inputs()[0].name if self._ort is not None else ""
        self._net = None if self._ort is not None else cv2.dnn.readNetFromONNX(str(model_path))
        self._out_names = self._net.getUnconnectedOutLayersNames() if self._net is not None else []

    def setInputSize(self, _size: tuple[int, int]) -> None:
        # SCRFD uses a fixed letterbox canvas (640x640) and rescales detections back to original pixels.
        return

    def setScoreThreshold(self, score_threshold: float) -> None:
        self.score_threshold = max(0.05, min(0.99, float(score_threshold)))

    def _anchor_centers(self, fh: int, fw: int, stride: int) -> Any:
        key = (fh, fw, stride)
        cached = self._anchor_cache.get(key)
        if cached is not None:
            return cached
        centers = self.np.stack(self.np.mgrid[:fh, :fw][::-1], axis=-1).astype(self.np.float32)
        centers = (centers * float(stride)).reshape((-1, 2))
        centers = self.np.stack([centers, centers], axis=1).reshape((-1, 2))
        self._anchor_cache[key] = centers
        return centers

    def detect(self, image: Any) -> tuple[int, Any]:
        if image is None or getattr(image, "size", 0) == 0:
            return 1, None
        ih, iw = image.shape[:2]
        if ih <= 0 or iw <= 0:
            return 1, None
        in_w, in_h = self.input_size
        im_ratio = float(ih) / float(iw)
        model_ratio = float(in_h) / float(in_w)
        if im_ratio > model_ratio:
            new_h = in_h
            new_w = max(1, int(round(new_h / im_ratio)))
        else:
            new_w = in_w
            new_h = max(1, int(round(new_w * im_ratio)))
        det_scale = float(new_h) / float(ih)
        resized = self.cv.resize(image, (new_w, new_h))
        canvas = self.np.zeros((in_h, in_w, 3), dtype=self.np.uint8)
        canvas[:new_h, :new_w, :] = resized
        blob = self.cv.dnn.blobFromImage(
            canvas, 1.0 / 128.0, (in_w, in_h), (127.5, 127.5, 127.5), swapRB=True
        )
        if self._ort is not None:
            outs = self._ort.run(None, {self._ort_input: blob.astype(self.np.float32, copy=False)})
        else:
            assert self._net is not None
            self._net.setInput(blob)
            outs = self._net.forward(self._out_names)

        by_n: dict[int, dict[int, Any]] = {}
        for out in outs:
            arr = self.np.asarray(out, dtype=self.np.float32)
            if arr.ndim == 3:
                arr = arr[0]
            if arr.ndim == 2:
                by_n.setdefault(int(arr.shape[0]), {})[int(arr.shape[1])] = arr

        scores_list: list[Any] = []
        bboxes_list: list[Any] = []
        kpss_list: list[Any] = []
        for stride in (8, 16, 32):
            fh, fw = in_h // stride, in_w // stride
            group = by_n.get(fh * fw * 2)
            if not group or 1 not in group or 4 not in group or 10 not in group:
                continue
            scores = group[1].reshape(-1)
            pos = self.np.where(scores >= self.score_threshold)[0]
            if pos.size == 0:
                continue
            ac = self._anchor_centers(fh, fw, stride)[pos]
            bp = group[4][pos] * float(stride)
            kp = group[10][pos] * float(stride)
            x1 = (ac[:, 0] - bp[:, 0]) / det_scale
            y1 = (ac[:, 1] - bp[:, 1]) / det_scale
            x2 = (ac[:, 0] + bp[:, 2]) / det_scale
            y2 = (ac[:, 1] + bp[:, 3]) / det_scale
            bboxes = self.np.stack([x1, y1, x2, y2], axis=-1)
            kps = self.np.empty((pos.size, 10), dtype=self.np.float32)
            for j in range(5):
                kps[:, j * 2] = (ac[:, 0] + kp[:, j * 2]) / det_scale
                kps[:, j * 2 + 1] = (ac[:, 1] + kp[:, j * 2 + 1]) / det_scale
            scores_list.append(scores[pos])
            bboxes_list.append(bboxes)
            kpss_list.append(kps)

        if not scores_list:
            return 1, None

        scores = self.np.concatenate(scores_list, axis=0)
        bboxes = self.np.concatenate(bboxes_list, axis=0)
        kpss = self.np.concatenate(kpss_list, axis=0)
        order = scores.argsort()[::-1]
        keep: list[int] = []
        while order.size > 0:
            i = int(order[0])
            keep.append(i)
            if order.size == 1:
                break
            rest = order[1:]
            xx1 = self.np.maximum(bboxes[i, 0], bboxes[rest, 0])
            yy1 = self.np.maximum(bboxes[i, 1], bboxes[rest, 1])
            xx2 = self.np.minimum(bboxes[i, 2], bboxes[rest, 2])
            yy2 = self.np.minimum(bboxes[i, 3], bboxes[rest, 3])
            inter = self.np.maximum(0.0, xx2 - xx1) * self.np.maximum(0.0, yy2 - yy1)
            area_i = max(0.0, float(bboxes[i, 2] - bboxes[i, 0])) * max(0.0, float(bboxes[i, 3] - bboxes[i, 1]))
            area_r = self.np.maximum(0.0, bboxes[rest, 2] - bboxes[rest, 0]) * self.np.maximum(
                0.0, bboxes[rest, 3] - bboxes[rest, 1]
            )
            iou = inter / self.np.maximum(area_i + area_r - inter, 1e-6)
            order = rest[iou <= self.nms_threshold]

        rows = self.np.empty((len(keep), 15), dtype=self.np.float32)
        for idx, k in enumerate(keep):
            bx1, by1, bx2, by2 = bboxes[k]
            rows[idx, 0] = bx1
            rows[idx, 1] = by1
            rows[idx, 2] = max(0.0, bx2 - bx1)
            rows[idx, 3] = max(0.0, by2 - by1)
            rows[idx, 4:14] = kpss[k]
            rows[idx, 14] = scores[k]
        return 1, rows


def create_face_detector(model_path: str | Path, *, score_threshold: float = 0.56) -> Any:
    """Instantiate SCRFDDetector for SCRFD ONNX weights, or OpenCV YuNet for YuNet weights."""
    path = Path(model_path)
    name = path.name.lower()
    if "scrfd" in name or name.startswith("det_"):
        return SCRFDDetector(path, score_threshold=score_threshold)
    import cv2  # type: ignore[import-not-found]

    return cv2.FaceDetectorYN.create(str(path), "", (320, 320), float(score_threshold), 0.30, 5000)


def extract_upper_body_descriptor(image: Any, bbox: Any) -> list[float]:
    """Compute a compact 24-dim normalized HSV histogram of the upper torso below a face bbox."""
    if image is None or getattr(image, "size", 0) == 0:
        return []
    if not isinstance(bbox, (list, tuple)) or len(bbox) < 4:
        return []
    try:
        import cv2  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]

        ih, iw = image.shape[:2]
        bx, by, bw, bh = (float(v) for v in bbox[:4])
        if bw < 16.0 or bh < 16.0:
            return []
        y1 = max(0, min(ih, int(round(by + bh * 1.15))))
        y2 = max(0, min(ih, int(round(by + bh * 2.55))))
        x1 = max(0, min(iw, int(round(bx - bw * 0.45))))
        x2 = max(0, min(iw, int(round(bx + bw * 1.45))))
        if y2 - y1 < 16 or x2 - x1 < 16:
            return []
        patch = image[y1:y2, x1:x2]
        if patch is None or getattr(patch, "size", 0) == 0:
            return []
        hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
        h_hist = cv2.calcHist([hsv], [0], None, [12], [0, 180]).reshape(-1).astype(np.float32)
        s_hist = cv2.calcHist([hsv], [1], None, [6], [0, 256]).reshape(-1).astype(np.float32)
        v_hist = cv2.calcHist([hsv], [2], None, [6], [0, 256]).reshape(-1).astype(np.float32)
        for hist in (h_hist, s_hist, v_hist):
            total = float(np.sum(hist))
            if total > 1e-6:
                hist /= total
        vec = np.concatenate([h_hist * 1.2, s_hist * 0.9, v_hist * 0.8], axis=0)
        norm = float(np.linalg.norm(vec))
        if norm <= 1e-6:
            return []
        return [round(float(v / norm), 4) for v in vec]
    except Exception:
        return []


class AdaFaceEmbedder:
    """512-d ArcFace WebFace600K / AdaFace runner with Horizontal-Flip TTA and quality norm."""

    def __init__(self, model_path: str | Path, *, flip_tta: bool = True) -> None:
        import cv2  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]

        self.cv = cv2
        self.np = np
        self.model_path = Path(model_path)
        self.flip_tta = bool(flip_tta)
        # AdaFace IR-50 expects BGR; ArcFace / InsightFace WebFace600K expects RGB.
        self.swap_rb = "adaface" not in self.model_path.name.lower()
        self._ort = _ort_session(self.model_path) if self.swap_rb else None
        self._ort_input = self._ort.get_inputs()[0].name if self._ort is not None else ""
        self.net = None if self._ort is not None else cv2.dnn.readNetFromONNX(str(self.model_path))
        self.out_layer = self.net.getUnconnectedOutLayersNames()[0] if self.net is not None else ""
        self.pre_norm_layer: str | None = None
        if self.net is not None and not self.swap_rb:
            for name in reversed(self.net.getLayerNames()):
                if self.net.getLayer(name).type in {"BatchNorm", "Gemm", "InnerProduct", "Scale"}:
                    self.pre_norm_layer = name
                    break

    def _forward_one(self, aligned_bgr_112: Any) -> tuple[list[float], float]:
        if self.swap_rb:
            blob = self.cv.dnn.blobFromImage(
                aligned_bgr_112, 1.0 / 127.5, (112, 112), (127.5, 127.5, 127.5), swapRB=True
            )
            if self._ort is not None:
                fin_out = self._ort.run(None, {self._ort_input: blob.astype(self.np.float32, copy=False)})[0]
            else:
                assert self.net is not None
                self.net.setInput(blob)
                fin_out = self.net.forward(self.out_layer)
            raw = fin_out.reshape(-1).astype(self.np.float32)
            quality_norm = float(self.np.linalg.norm(raw))
            return _normalize(raw.tolist()), quality_norm

        arr = (aligned_bgr_112.astype(self.np.float32) - 127.5) / 127.5
        blob = self.np.transpose(arr, (2, 0, 1))[None, ...]
        assert self.net is not None
        self.net.setInput(blob)
        if self.pre_norm_layer and self.pre_norm_layer != self.out_layer:
            pre_out, fin_out = self.net.forward([self.pre_norm_layer, self.out_layer])
            quality_norm = float(self.np.linalg.norm(pre_out.reshape(-1).astype(self.np.float32)))
        else:
            fin_out = self.net.forward(self.out_layer)
            quality_norm = float(self.np.linalg.norm(fin_out.reshape(-1).astype(self.np.float32)))
        vec = fin_out.reshape(-1).astype(self.np.float32).tolist()
        return _normalize(vec), quality_norm

    def embed(self, aligned_bgr_112: Any) -> tuple[list[float], float]:
        if aligned_bgr_112 is None or getattr(aligned_bgr_112, "size", 0) == 0:
            return [], 0.0
        unit_a, norm_a = self._forward_one(aligned_bgr_112)
        if not unit_a:
            return [], 0.0
        if not self.flip_tta:
            return unit_a, round(norm_a, 3)
        flipped = self.cv.flip(aligned_bgr_112, 1)
        unit_b, norm_b = self._forward_one(flipped)
        if not unit_b or len(unit_b) != len(unit_a):
            return unit_a, round(norm_a, 3)
        combined = _normalize([a + b for a, b in zip(unit_a, unit_b)])
        return (combined or unit_a), round(0.5 * (norm_a + norm_b), 3)


ArcFaceEmbedder = AdaFaceEmbedder


def extract_video_track_frames(
    media_path: str,
    source_start: float,
    source_end: float | None,
    count: int,
    output_dir: Path,
) -> list[dict[str, Any]]:
    """Decode a chronological sequence of video frames in one ffmpeg pass for face tracking."""
    if shutil.which("ffmpeg") is None:
        return []
    source = Path(media_path)
    if not source.is_file():
        return []
    start = max(0.0, float(source_start or 0.0))
    end = float(source_end) if source_end is not None else start + 3.0
    if end <= start:
        end = start + 1.0
    span = max(0.25, end - start)
    base_count = max(2, int(count))
    # Scale coverage smoothly for longer Takes so inter-frame gaps stay trackable
    # and every actor appearing in a clip is reliably captured.
    if base_count <= 8:
        adaptive_count = max(base_count, min(base_count * 2, int(round(span / 2.8))))
        target = max(2, min(adaptive_count, max(3, int(round(span * 1.0)))))
    else:
        adaptive_count = max(base_count, min(48, int(round(span / 1.5))))
        target = max(2, min(adaptive_count, max(4, int(round(span * 1.25)))))
    sample_fps = max(0.05, min(4.0, float(target) / span))
    output_dir.mkdir(parents=True, exist_ok=True)
    pattern = output_dir / "track-%03d.jpg"

    def _run_extract(use_nokey: bool) -> list[Path]:
        for stale in output_dir.glob("track-*.jpg"):
            stale.unlink(missing_ok=True)
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
        ]
        if use_nokey:
            cmd.extend(["-discard", "nokey"])
        cmd.extend([
            "-ss",
            f"{start:.3f}",
            "-t",
            f"{span:.3f}",
            "-i",
            str(source),
            "-vf",
            f"fps={sample_fps:.4f},scale=720:-2",
            "-frames:v",
            str(target),
            "-q:v",
            "3",
            str(pattern),
        ])
        try:
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return []
        return [p for p in sorted(output_dir.glob("track-*.jpg")) if p.is_file() and p.stat().st_size > 0]

    min_nokey_acceptable = max(2, min(target, int(round(target * 0.55))))
    emitted = _run_extract(use_nokey=True)
    if len(emitted) < min_nokey_acceptable:
        emitted = _run_extract(use_nokey=False)
    if not emitted:
        return _default_extract_frames(media_path, source_start, source_end, count, output_dir)

    frames: list[dict[str, Any]] = []
    n_emitted = len(emitted)
    for idx, frame_path in enumerate(emitted):
        frames.append(
            {
                "path": str(frame_path),
                "source_time": start + (idx + 0.5) * span / n_emitted,
            }
        )
    return frames


def extract_local_burst_frames(
    media_path: str,
    center_time: float,
    output_dir: Path,
    *,
    window_radius_sec: float = 0.75,
    count: int = 7,
    camera: str = "",
    clip_id: str = "",
    face_crop_dir: str = "",
) -> list[dict[str, Any]]:
    """Decode a tiny local burst around a suboptimal detection to find an open-eyed frontal frame."""
    if shutil.which("ffmpeg") is None:
        return []
    source = Path(media_path)
    if not source.is_file():
        return []
    center = max(0.0, float(center_time or 0.0))
    start = max(0.0, center - max(0.25, float(window_radius_sec)))
    span = max(0.5, float(window_radius_sec) * 2.0)
    target = max(3, min(9, int(count)))
    fps = max(1.0, min(6.0, float(target) / span))
    output_dir.mkdir(parents=True, exist_ok=True)
    tag = f"burst-{int(round(center * 100)):06d}"
    pattern = output_dir / f"{tag}-%02d.jpg"
    existing = [p for p in sorted(output_dir.glob(f"{tag}-*.jpg")) if p.is_file() and p.stat().st_size > 0]
    if not existing:
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{start:.3f}",
            "-t",
            f"{span:.3f}",
            "-i",
            str(source),
            "-vf",
            f"fps={fps:.3f},scale=720:-2",
            "-frames:v",
            str(target),
            "-q:v",
            "3",
            str(pattern),
        ]
        try:
            subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20)
        except (OSError, subprocess.SubprocessError):
            return []
        existing = [p for p in sorted(output_dir.glob(f"{tag}-*.jpg")) if p.is_file() and p.stat().st_size > 0]

    frames: list[dict[str, Any]] = []
    n_emitted = len(existing)
    for idx, frame_path in enumerate(existing):
        frames.append(
            {
                "path": str(frame_path),
                "source_time": start + (idx + 0.5) * span / max(1, n_emitted),
                "camera": camera,
                "clip_id": clip_id,
                "media_path": str(source),
                "face_crop_dir": face_crop_dir,
            }
        )
    return frames


def _needs_burst_refinement(det: dict[str, Any]) -> bool:
    """Return True when a track's best detection still suffers from blink, head-down, blur, or occlusion."""
    if bool(det.get("is_eyes_closed")) or bool(det.get("is_blurry")) or bool(det.get("is_occluded")):
        return True
    if bool(det.get("edge_clipped")):
        return True
    frontal = det.get("frontal_score")
    if isinstance(frontal, (int, float)) and float(frontal) < 0.60:
        return True
    return False


def _is_high_confidence_det(det: dict[str, Any]) -> bool:
    """Return True when a single detection is clean, unoccluded, open-eyed, upright, and well-sized."""
    if (
        bool(det.get("is_eyes_closed"))
        or bool(det.get("is_blurry"))
        or bool(det.get("is_occluded"))
        or bool(det.get("edge_clipped"))
    ):
        return False
    frontal = float(det.get("frontal_score", 0.0) or 0.0)
    bb = det.get("bbox") or [0, 0, 0, 0]
    min_side = min(float(bb[2]), float(bb[3])) if isinstance(bb, (list, tuple)) and len(bb) >= 4 else 0.0
    return frontal >= 0.60 and min_side >= 44.0


def _bbox_iou(a: list[float], b: list[float]) -> float:
    ax1, ay1, aw, ah = a[:4]
    bx1, by1, bw, bh = b[:4]
    ax2, ay2 = ax1 + aw, ay1 + ah
    bx2, by2 = bx1 + bw, by1 + bh
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0.0:
        return 0.0
    union = max(1e-6, aw * ah + bw * bh - inter)
    return inter / union


def _track_match_score(prev_det: dict[str, Any], cur_det: dict[str, Any]) -> float:
    pb = prev_det["bbox"]
    cb = cur_det["bbox"]
    iou = _bbox_iou(pb, cb)
    pcx, pcy = pb[0] + pb[2] * 0.5, pb[1] + pb[3] * 0.5
    ccx, ccy = cb[0] + cb[2] * 0.5, cb[1] + cb[3] * 0.5
    diag = max(16.0, math.hypot((pb[2] + cb[2]) * 0.5, (pb[3] + cb[3]) * 0.5))
    dist_ratio = math.hypot(ccx - pcx, ccy - pcy) / diag
    area_a = max(1.0, pb[2] * pb[3])
    area_b = max(1.0, cb[2] * cb[3])
    scale_ratio = min(area_a, area_b) / max(area_a, area_b)
    if scale_ratio < 0.45:
        return -1.0
    if iou < 0.15 and dist_ratio > 0.85:
        return -1.0
    return iou + 0.5 * max(0.0, 1.0 - dist_ratio)


def _split_inconsistent_track(items: list[dict[str, Any]], split_cos: float = 0.28) -> list[list[dict[str, Any]]]:
    """Split a track if embedded frames indicate a sudden cut between two different people."""
    if len(items) < 2:
        return [items]
    embedded = [it for it in items if it.get("embedding")]
    if len(embedded) < 2:
        return [items]
    anchor = max(embedded, key=lambda it: float(it.get("quality_norm", 0.0) or 0.0))
    keep: list[dict[str, Any]] = []
    other: list[dict[str, Any]] = []
    for it in items:
        emb = it.get("embedding")
        if not emb or _cosine(anchor["embedding"], emb) >= split_cos:
            keep.append(it)
        else:
            other.append(it)
    if not other:
        return [items]
    return [keep, other]


def build_camera_face_tracks(
    frames: list[dict[str, Any]],
    *,
    detect_fn: Callable[[dict[str, Any]], list[dict[str, Any]]],
    embed_fn: Callable[[dict[str, Any], dict[str, Any]], tuple[list[float], float]],
    write_crop_fn: Callable[[dict[str, Any], list[float], int], str],
    model_name: str,
    max_gap_sec: float = 2.5,
    best_k: int = 3,
    refine_burst_fn: Callable[[dict[str, Any], dict[str, Any]], list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Link per-camera detections into spatio-temporal tracks, refine suboptimal best frames, then embed top-K."""
    by_camera: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for frame in frames:
        by_camera[str(frame.get("camera", "") or "?")].append(frame)

    raw_tracks: list[tuple[str, list[dict[str, Any]]]] = []
    for camera, cam_frames in sorted(by_camera.items()):
        ordered = sorted(
            cam_frames,
            key=lambda item: (float(item.get("source_time", 0) or 0), str(item.get("path", ""))),
        )
        # Scale track-linking gap to actual sampling cadence so longer Takes do not shatter into 1-frame islands.
        eff_gap_sec = float(max_gap_sec)
        if len(ordered) >= 2:
            steps = sorted(
                max(0.0, float(ordered[i + 1].get("source_time", 0) or 0) - float(ordered[i].get("source_time", 0) or 0))
                for i in range(len(ordered) - 1)
            )
            positive_steps = [s for s in steps if s > 0.05]
            if positive_steps:
                median_step = positive_steps[len(positive_steps) // 2]
                eff_gap_sec = max(eff_gap_sec, min(9.0, median_step * 2.2))

        active_tracks: list[list[dict[str, Any]]] = []
        finished_tracks: list[list[dict[str, Any]]] = []

        for frame in ordered:
            t_cur = float(frame.get("source_time", 0) or 0)
            dets = detect_fn(frame)
            still_active: list[list[dict[str, Any]]] = []
            for tr in active_tracks:
                if t_cur - float(tr[-1]["source_time"]) > eff_gap_sec:
                    finished_tracks.append(tr)
                else:
                    still_active.append(tr)
            active_tracks = still_active

            if not dets:
                continue

            pairs: list[tuple[float, int, int]] = []
            for ti, tr in enumerate(active_tracks):
                for di, det in enumerate(dets):
                    sc = _track_match_score(tr[-1], det)
                    if sc > 0.0:
                        pairs.append((sc, ti, di))
            pairs.sort(reverse=True)
            used_t: set[int] = set()
            used_d: set[int] = set()
            for _sc, ti, di in pairs:
                if ti in used_t or di in used_d:
                    continue
                active_tracks[ti].append(dets[di])
                used_t.add(ti)
                used_d.add(di)
            for di, det in enumerate(dets):
                if di not in used_d:
                    active_tracks.append([det])

        finished_tracks.extend(active_tracks)
        for idx, tr in enumerate(finished_tracks, start=1):
            raw_tracks.append((f"{camera}:{idx:03d}", tr))

    result: list[dict[str, Any]] = []
    burst_budget = 10
    for base_track_id, observations in raw_tracks:
        # Rank detections by readability & run up to 2 spaced local ±0.75s bursts if best frame blinked / bowed / occluded
        ranked = sorted(
            observations,
            key=lambda item: face_observation_rank(item, float(item.get("confidence", 0) or 0)),
            reverse=True,
        )
        if refine_burst_fn is not None and burst_budget > 0 and ranked and _needs_burst_refinement(ranked[0]):
            tried_times: list[float] = []
            track_attempts = 0
            for anchor in list(ranked):
                if burst_budget <= 0 or track_attempts >= 2:
                    break
                if ranked and _is_high_confidence_det(ranked[0]):
                    break
                t_anc = float(anchor.get("source_time", anchor["frame"].get("source_time", 0)) or 0)
                if any(abs(t_anc - prev_t) < 1.5 for prev_t in tried_times):
                    continue
                burst_frames = refine_burst_fn(anchor["frame"], anchor)
                tried_times.append(t_anc)
                if not burst_frames:
                    continue
                burst_budget -= 1
                track_attempts += 1
                added: list[dict[str, Any]] = []
                for b_frame in burst_frames:
                    for cand in detect_fn(b_frame):
                        if _track_match_score(anchor, cand) > 0.25:
                            added.append(cand)
                if added:
                    observations = list(observations) + added
                    ranked = sorted(
                        observations,
                        key=lambda item: face_observation_rank(item, float(item.get("confidence", 0) or 0)),
                        reverse=True,
                    )
        to_embed = ranked[: max(1, min(best_k, len(ranked)))]
        confident_embedded = 0
        for item in to_embed:
            vec, qnorm = embed_fn(item["frame"], item)
            if vec:
                item["embedding"] = vec
                item["quality_norm"] = qnorm
                if _is_high_confidence_det(item) and (qnorm <= 0.0 or qnorm >= 17.5):
                    confident_embedded += 1
                    if confident_embedded >= 3:
                        break

        subtracks = _split_inconsistent_track(observations)
        for sub_idx, sub_obs in enumerate(subtracks):
            embedded = [it for it in sub_obs if it.get("embedding")]
            if not embedded:
                continue
            norms = [float(it.get("quality_norm", 0.0) or 0.0) for it in embedded]
            best_norm = max(norms)
            med_norm = sorted(norms)[len(norms) // 2]

            best = max(
                embedded,
                key=lambda item: face_observation_rank(item, float(item.get("confidence", 0) or 0)),
            )
            bb = best.get("bbox") or [0, 0, 0, 0]
            min_side = min(float(bb[2]), float(bb[3])) if len(bb) >= 4 else 0.0
            edge_clipped = bool(best.get("edge_clipped"))
            is_occluded = bool(best.get("is_occluded"))
            frontal = float(best.get("frontal_score", 0.5) or 0.5)

            # Drop unreadable single-frame background flashes
            if len(sub_obs) == 1:
                if best_norm > 0.0 and (
                    best_norm < 13.0
                    or (edge_clipped and best_norm < 16.5)
                    or (is_occluded and best_norm < 17.0)
                    or (frontal < 0.22 and best_norm < 15.0)
                ):
                    continue

            usable = [it for it in embedded if float(it.get("quality_norm", 20.0) or 20.0) >= 12.5] or embedded
            # Keep the track centroid pure: when clean frames exist, exclude occluded / blurry / closed-eye frames
            clean_usable = [
                it
                for it in usable
                if not bool(it.get("is_occluded"))
                and not bool(it.get("is_blurry"))
                and not bool(it.get("is_eyes_closed"))
            ]
            centroid_pool = clean_usable or usable
            weights = [
                max(0.15, float(it.get("quality_norm", 18.0) or 18.0) - 10.0)
                * (0.4 + 0.6 * float(it.get("frontal_score", 0.5) or 0.5))
                for it in centroid_pool
            ]
            vector = _centroid([it["embedding"] for it in centroid_pool], weights)
            if not vector:
                continue

            frame = best["frame"]
            times = [float(it["frame"].get("source_time", 0) or 0) for it in sub_obs]
            frame_keys = list(
                dict.fromkeys(str(it["frame"].get("path", "") or "") for it in sub_obs if it["frame"].get("path"))
            )
            face_crop_path = write_crop_fn(
                frame,
                list(best["bbox"]),
                int(best.get("face_index", 0) or 0),
            )
            is_blurry = bool(best.get("is_blurry"))
            is_monochrome = bool(best.get("is_monochrome"))
            is_eyes_closed = bool(best.get("is_eyes_closed"))
            track_tier = (
                "core"
                if (
                    not edge_clipped
                    and not is_occluded
                    and not is_blurry
                    and not is_monochrome
                    and not is_eyes_closed
                    and best_norm >= ADAFACE_CORE_QUALITY_NORM
                    and frontal >= 0.30
                    and min_side >= 32.0
                )
                else "weak"
            )
            sub_confident_frames = sum(
                1
                for it in embedded
                if _is_high_confidence_det(it)
                and (float(it.get("quality_norm", 0.0) or 0.0) <= 0.0 or float(it.get("quality_norm", 0.0) or 0.0) >= 16.5)
            )
            track_confident = bool(
                _is_high_confidence_det(best)
                and (best_norm <= 0.0 or best_norm >= 16.5)
            )
            track_id = base_track_id if sub_idx == 0 else f"{base_track_id}.{sub_idx}"
            clothing_hist = best.get("clothing_hist")
            if not clothing_hist:
                for cand_it in centroid_pool:
                    if cand_it.get("clothing_hist"):
                        clothing_hist = cand_it["clothing_hist"]
                        break
            metadata: dict[str, Any] = {
                "source": "video-face-track",
                "track_id": track_id,
                "track_tier": track_tier,
                "track_confident": track_confident,
                "confident_frame_count": sub_confident_frames,
                "camera": str(frame.get("camera", "") or ""),
                "frame_count": len(sub_obs),
                "frame_keys": frame_keys,
                "face_crop_path": face_crop_path,
                "source_frame_path": str(frame.get("path", "") or ""),
                "source_time": float(frame.get("source_time", 0) or 0),
                "bbox": best["bbox"],
                "landmarks": best["landmarks"],
                "frontal_score": frontal,
                "quality_norm": best_norm,
                "median_quality_norm": round(med_norm, 3),
                "edge_clipped": edge_clipped,
                "frame_width": best.get("frame_width"),
                "frame_height": best.get("frame_height"),
                "model": model_name,
            }
            if isinstance(clothing_hist, list) and clothing_hist:
                metadata["clothing_hist"] = clothing_hist
            for metric_key in (
                "sharpness",
                "chroma_mean",
                "chroma_std",
                "hsv_s_p75",
                "is_monochrome",
                "is_blurry",
                "is_occluded",
                "min_face_side",
                "eye_open_score",
                "is_eyes_closed",
            ):
                if metric_key in best:
                    metadata[metric_key] = best[metric_key]
            result.append(
                {
                    "embedding": vector,
                    "confidence": sum(float(it.get("confidence", 0) or 0) for it in sub_obs) / len(sub_obs),
                    "start": min(times) if times else 0.0,
                    "end": max(times) if times else 0.0,
                    "clip_id": str(frame.get("clip_id", "") or ""),
                    "metadata": metadata,
                }
            )
    return result


def _tracks_conflict(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Exact-frame or overlapping-time Cannot-Link within the same (group_id, camera)."""
    fka = a.get("frame_keys") or set()
    fkb = b.get("frame_keys") or set()
    if fka and fkb and (fka & fkb):
        return True
    if a["gc"] != b["gc"]:
        return False
    sa, ea = float(a.get("start", 0.0)), float(a.get("end", 0.0))
    sb, eb = float(b.get("start", 0.0)), float(b.get("end", 0.0))
    if ea > sa and eb > sb:
        return min(ea, eb) - max(sa, sb) >= 0.25
    return abs(sa - sb) <= 0.05


def _cluster_conflicts(ca_indices: list[int], cb_indices: list[int], tracks: list[dict[str, Any]]) -> bool:
    for ia in ca_indices:
        ta = tracks[ia]
        for ib in cb_indices:
            if _tracks_conflict(ta, tracks[ib]):
                return True
    return False


def _is_core_track(track: dict[str, Any]) -> bool:
    if (
        bool(track.get("is_occluded"))
        or bool(track.get("is_blurry"))
        or bool(track.get("is_monochrome"))
        or bool(track.get("is_eyes_closed"))
        or bool(track.get("edge_clipped"))
    ):
        return False
    tier = track.get("track_tier")
    if tier == "core":
        return True
    if tier == "weak":
        return False
    qnorm = track.get("quality_norm")
    if qnorm is None:
        return True
    frontal = float(track.get("frontal_score", 0.5) or 0.5)
    bw = float(track.get("bw", 64.0) or 64.0)
    bh = float(track.get("bh", 64.0) or 64.0)
    return float(qnorm) >= ADAFACE_CORE_QUALITY_NORM and frontal >= 0.30 and min(bw, bh) >= 32.0


def _clothing_similarity(tracks: list[dict[str, Any]], members_a: list[int], members_b: list[int]) -> float:
    """Max upper-body HSV cosine similarity across tracks in two clusters."""
    hists_a = [tracks[i]["clothing_hist"] for i in members_a[:24] if tracks[i].get("clothing_hist")]
    hists_b = [tracks[i]["clothing_hist"] for i in members_b[:24] if tracks[i].get("clothing_hist")]
    if not hists_a or not hists_b:
        return -1.0
    best = -1.0
    for ha in hists_a:
        for hb in hists_b:
            if len(ha) == len(hb):
                sim = _cosine(ha, hb)
                if sim > best:
                    best = sim
    return best


def cluster_face_tracks(
    tracks: list[dict[str, Any]],
    *,
    confirmed_anchors: list[dict[str, Any]] | None = None,
    core_threshold: float = 0.36,
    attach_threshold: float = 0.34,
    min_core_takes: int = 2,
) -> dict[str, Any]:
    """Two-stage global constrained clustering with anti-collapse gates and cross-pose bridge merging."""
    if not tracks:
        return {"clusters": [], "dropped_indices": []}

    norm_tracks: list[dict[str, Any]] = []
    for idx, tr in enumerate(tracks):
        vec = _normalize(list(tr.get("embedding") or []))
        if not vec:
            continue
        meta = tr.get("metadata") if isinstance(tr.get("metadata"), dict) else {}
        bb = meta.get("bbox") or tr.get("bbox") or [0, 0, 64, 64]
        bw = float(bb[2]) if isinstance(bb, (list, tuple)) and len(bb) >= 4 else 64.0
        bh = float(bb[3]) if isinstance(bb, (list, tuple)) and len(bb) >= 4 else 64.0
        raw_fks = meta.get("frame_keys") or []
        fks = {str(k) for k in raw_fks if k}
        sfp = str(meta.get("source_frame_path", "") or "")
        if sfp:
            fks.add(sfp)
        qnorm = meta.get("quality_norm", tr.get("quality_norm"))
        raw_cloth = meta.get("clothing_hist", tr.get("clothing_hist"))
        cloth_vec = _normalize(raw_cloth) if isinstance(raw_cloth, list) and len(raw_cloth) >= 8 else []
        norm_tracks.append(
            {
                "orig_idx": idx,
                "vec": vec,
                "clothing_hist": cloth_vec,
                "group_id": str(tr.get("group_id", "") or ""),
                "camera": str(meta.get("camera", tr.get("camera", "")) or "?"),
                "gc": (str(tr.get("group_id", "") or ""), str(meta.get("camera", tr.get("camera", "")) or "?")),
                "start": float(tr.get("start", 0.0) or 0.0),
                "end": float(tr.get("end", 0.0) or 0.0),
                "frame_keys": fks,
                "quality_norm": float(qnorm) if isinstance(qnorm, (int, float)) else None,
                "frontal_score": float(meta.get("frontal_score", tr.get("frontal_score", 0.5)) or 0.5),
                "edge_clipped": bool(meta.get("edge_clipped", tr.get("edge_clipped", False))),
                "is_blurry": bool(meta.get("is_blurry", tr.get("is_blurry", False))),
                "is_monochrome": bool(meta.get("is_monochrome", tr.get("is_monochrome", False))),
                "is_eyes_closed": bool(meta.get("is_eyes_closed", tr.get("is_eyes_closed", False))),
                "is_occluded": bool(meta.get("is_occluded", tr.get("is_occluded", False))),
                "track_tier": meta.get("track_tier", tr.get("track_tier")),
                "bw": bw,
                "bh": bh,
            }
        )

    if not norm_tracks:
        return {"clusters": [], "dropped_indices": list(range(len(tracks)))}

    n_tracks = len(norm_tracks)
    try:
        import numpy as np  # type: ignore[import-not-found]
    except ImportError:
        np = None  # type: ignore[assignment]

    # Pre-compute exact conflict adjacency sets O(N * local_group)
    conflict_with: list[set[int]] = [set() for _ in range(n_tracks)]
    by_fk: dict[str, list[int]] = defaultdict(list)
    by_gc: dict[tuple[str, str], list[int]] = defaultdict(list)
    for i, t in enumerate(norm_tracks):
        for fk in t["frame_keys"]:
            by_fk[fk].append(i)
        by_gc[t["gc"]].append(i)
    for idxs in by_fk.values():
        if len(idxs) > 1:
            for a_i in range(len(idxs)):
                ia = idxs[a_i]
                for b_i in range(a_i + 1, len(idxs)):
                    ib = idxs[b_i]
                    conflict_with[ia].add(ib)
                    conflict_with[ib].add(ia)
    for idxs in by_gc.values():
        if len(idxs) > 1:
            for a_i in range(len(idxs)):
                ia = idxs[a_i]
                ta = norm_tracks[ia]
                sa, ea = ta["start"], ta["end"]
                for b_i in range(a_i + 1, len(idxs)):
                    ib = idxs[b_i]
                    if ib in conflict_with[ia]:
                        continue
                    tb = norm_tracks[ib]
                    sb, eb = tb["start"], tb["end"]
                    overlap = (min(ea, eb) - max(sa, sb) >= 0.25) if (ea > sa and eb > sb) else (abs(sa - sb) <= 0.05)
                    if overlap:
                        conflict_with[ia].add(ib)
                        conflict_with[ib].add(ia)

    core_indices = [i for i, t in enumerate(norm_tracks) if _is_core_track(t)]
    weak_indices = [i for i, t in enumerate(norm_tracks) if not _is_core_track(t)]
    if not core_indices:
        # Never allow blurry/occluded OTS tracks to snowball into a fake core cluster with each other.
        non_blur = [i for i, t in enumerate(norm_tracks) if not t["is_blurry"] and not t["is_occluded"]]
        if non_blur:
            core_indices = non_blur
            weak_indices = [i for i in range(n_tracks) if i not in set(non_blur)]
        else:
            return {"clusters": [], "dropped_indices": [t["orig_idx"] for t in norm_tracks]}

    V_np = np.asarray([t["vec"] for t in norm_tracks], dtype=np.float32) if np is not None else None
    S_np = (V_np @ V_np.T) if V_np is not None else None

    # Pre-compress near-duplicates (cos >= 0.64) respecting Cannot-Link
    order = sorted(
        core_indices,
        key=lambda i: -((norm_tracks[i]["quality_norm"] or 18.0) * (0.5 + norm_tracks[i]["frontal_score"])),
    )
    micro: list[dict[str, Any]] = []
    if np is not None and V_np is not None:
        micro_centroids: list[Any] = []
        for i in order:
            tr = norm_tracks[i]
            v_i = V_np[i]
            c_i = conflict_with[i]
            best_c = -1
            best_s = 0.64
            if micro_centroids:
                sims = np.asarray(micro_centroids, dtype=np.float32) @ v_i
                for ci in np.argsort(-sims):
                    sc = float(sims[int(ci)])
                    if sc <= best_s:
                        break
                    if not (c_i & micro[int(ci)]["member_set"]):
                        best_s = sc
                        best_c = int(ci)
                        break
            w = max(1.0, (tr["quality_norm"] or 18.0) - 10.0)
            if best_c >= 0:
                c = micro[best_c]
                c["members"].append(i)
                c["member_set"].add(i)
                c["conflicts"] |= c_i
                c["sum_vec"] = c["sum_vec"] + v_i * w
                norm_s = float(np.linalg.norm(c["sum_vec"]))
                cent = (c["sum_vec"] / norm_s) if norm_s > 1e-12 else v_i
                c["centroid_np"] = cent
                micro_centroids[best_c] = cent
            else:
                micro.append(
                    {
                        "members": [i],
                        "member_set": {i},
                        "conflicts": set(c_i),
                        "sum_vec": v_i * w,
                        "centroid_np": v_i,
                        "anchor_id": None,
                    }
                )
                micro_centroids.append(v_i)
        for c in micro:
            c["centroid"] = c["centroid_np"].tolist()
    else:
        for i in order:
            tr = norm_tracks[i]
            c_i = conflict_with[i]
            best_c = -1
            best_s = 0.64
            for ci, c in enumerate(micro):
                if c_i & c["member_set"]:
                    continue
                s = _cosine(tr["vec"], c["centroid"])
                if s > best_s:
                    best_s = s
                    best_c = ci
            w = max(1.0, (tr["quality_norm"] or 18.0) - 10.0)
            if best_c >= 0:
                c = micro[best_c]
                c["members"].append(i)
                c["member_set"].add(i)
                c["conflicts"] |= c_i
                c["weights"].append(w)
                c["centroid"] = _centroid([norm_tracks[m]["vec"] for m in c["members"]], c["weights"])
            else:
                micro.append(
                    {
                        "members": [i],
                        "member_set": {i},
                        "conflicts": set(c_i),
                        "weights": [w],
                        "centroid": tr["vec"],
                        "anchor_id": None,
                    }
                )

    # Seed confirmed anchors if provided
    anchors = [a for a in (confirmed_anchors or []) if a.get("centroid") and a.get("identity_id")]
    if anchors:
        for c in micro:
            best_a = None
            best_s = core_threshold + 0.04
            for anc in anchors:
                if len(anc["centroid"]) != len(c["centroid"]):
                    continue
                s = _cosine(c["centroid"], anc["centroid"])
                if s >= best_s:
                    best_s = s
                    best_a = anc["identity_id"]
            if best_a:
                c["anchor_id"] = best_a

    # Stage 1: Global Constrained Average-Linkage HAC
    is_high_dim = bool(norm_tracks and len(norm_tracks[0]["vec"]) >= 256)
    conflict_override_sim = 0.66 if is_high_dim else 0.78
    if np is not None and S_np is not None:
        while len(micro) > 1:
            C = np.stack([c["centroid_np"] for c in micro], axis=0)
            csim = C @ C.T
            np.fill_diagonal(csim, -1.0)
            iu = np.triu_indices(len(micro), k=1)
            pair_sims = csim[iu]
            cand_mask = pair_sims >= core_threshold
            if not np.any(cand_mask):
                break
            cand_rows = iu[0][cand_mask]
            cand_cols = iu[1][cand_mask]
            cand_scores = pair_sims[cand_mask]
            best_pair: tuple[int, int] | None = None
            for idx in np.argsort(-cand_scores):
                a = int(cand_rows[idx])
                b = int(cand_cols[idx])
                ca = micro[a]
                cb = micro[b]
                if ca["anchor_id"] and cb["anchor_id"] and ca["anchor_id"] != cb["anchor_id"]:
                    continue
                thresh = core_threshold + (0.04 if (ca["anchor_id"] or cb["anchor_id"]) else 0.0)
                cand_sim = float(cand_scores[idx])
                if cand_sim < thresh:
                    continue
                ma = ca["members"][:16]
                mb = cb["members"][:16]
                cross = np.sort(S_np[np.ix_(ma, mb)].ravel())
                top_k = cross[-min(4, cross.size):]
                top_k_mean = float(np.mean(top_k)) if top_k.size else 0.0
                if top_k.size == 0 or top_k_mean < thresh - 0.02:
                    continue
                # Anti-bimodal guard: two crisp multi-track clusters of different people
                # can share a handful of 0.38-0.42 edge pairs while their median pairwise
                # similarity is only ~0.26. Require consistent cross-cluster median and
                # stronger centroid agreement when both clusters are frontal.
                if is_high_dim and min(len(ma), len(mb)) >= 3:
                    med_cross = float(np.median(cross))
                    if med_cross < 0.34:
                        continue
                    fa = sorted(norm_tracks[m]["frontal_score"] for m in ca["members"])
                    fb = sorted(norm_tracks[m]["frontal_score"] for m in cb["members"])
                    if fa[len(fa) // 2] >= 0.65 and fb[len(fb) // 2] >= 0.65 and cand_sim < max(thresh, 0.44):
                        continue
                if ca["conflicts"] & cb["member_set"]:
                    # Hard Cannot-Link prevents merging two co-occurring actors in the same frame.
                    # Override when identity certainty is overwhelming (e.g. same actor split by
                    # camera-pan track drift or _split_inconsistent_track sharing a boundary frame:
                    # 512-D WebFace600K different-person centroids stay < 0.35, while same-actor
                    # fragments hit 0.70-0.96).
                    overwhelming_same = cand_sim >= conflict_override_sim and top_k_mean >= conflict_override_sim
                    if not overwhelming_same:
                        if cand_sim < 0.72 or min(len(ca["members"]), len(cb["members"])) < 3:
                            continue
                        n_conf = sum(1 for m in cb["members"] if conflict_with[m] & ca["member_set"])
                        if n_conf / float(min(len(ca["members"]), len(cb["members"]))) >= 0.15:
                            continue
                best_pair = (a, b)
                break
            if best_pair is None:
                break
            a, b = best_pair
            ca = micro[a]
            cb = micro[b]
            ca["members"].extend(cb["members"])
            ca["member_set"] |= cb["member_set"]
            ca["conflicts"] |= cb["conflicts"]
            ca["sum_vec"] = ca["sum_vec"] + cb["sum_vec"]
            norm_s = float(np.linalg.norm(ca["sum_vec"]))
            if norm_s > 1e-12:
                ca["centroid_np"] = ca["sum_vec"] / norm_s
                ca["centroid"] = ca["centroid_np"].tolist()
            if not ca["anchor_id"] and cb["anchor_id"]:
                ca["anchor_id"] = cb["anchor_id"]
            micro.pop(b)
    else:
        while len(micro) > 1:
            best_pair_py: tuple[int, int] | None = None
            best_score = -1.0
            for a in range(len(micro)):
                ca = micro[a]
                for b in range(a + 1, len(micro)):
                    cb = micro[b]
                    if ca["anchor_id"] and cb["anchor_id"] and ca["anchor_id"] != cb["anchor_id"]:
                        continue
                    thresh = core_threshold + (0.04 if (ca["anchor_id"] or cb["anchor_id"]) else 0.0)
                    sc = _cosine(ca["centroid"], cb["centroid"])
                    if sc < thresh:
                        continue
                    ma = ca["members"][:16]
                    mb = cb["members"][:16]
                    cross = sorted((_cosine(norm_tracks[ia]["vec"], norm_tracks[ib]["vec"]) for ia in ma for ib in mb), reverse=True)
                    top_k = cross[: min(4, len(cross))]
                    top_k_mean = (sum(top_k) / len(top_k)) if top_k else 0.0
                    if not top_k or top_k_mean < thresh - 0.02:
                        continue
                    if is_high_dim and min(len(ma), len(mb)) >= 3:
                        med_cross = cross[len(cross) // 2]
                        if med_cross < 0.34:
                            continue
                        fa = sorted(norm_tracks[m]["frontal_score"] for m in ca["members"])
                        fb = sorted(norm_tracks[m]["frontal_score"] for m in cb["members"])
                        if fa[len(fa) // 2] >= 0.65 and fb[len(fb) // 2] >= 0.65 and sc < max(thresh, 0.44):
                            continue
                    if ca["conflicts"] & cb["member_set"]:
                        overwhelming_same = sc >= conflict_override_sim and top_k_mean >= conflict_override_sim
                        if not overwhelming_same:
                            if sc < 0.72 or min(len(ca["members"]), len(cb["members"])) < 3:
                                continue
                            n_conf = sum(1 for m in cb["members"] if conflict_with[m] & ca["member_set"])
                            if n_conf / float(min(len(ca["members"]), len(cb["members"]))) >= 0.15:
                                continue
                    if sc > best_score:
                        best_score = sc
                        best_pair_py = (a, b)
            if best_pair_py is None:
                break
            a, b = best_pair_py
            micro[a]["members"].extend(micro[b]["members"])
            micro[a]["member_set"] |= micro[b]["member_set"]
            micro[a]["conflicts"] |= micro[b]["conflicts"]
            micro[a]["weights"].extend(micro[b]["weights"])
            micro[a]["centroid"] = _centroid([norm_tracks[m]["vec"] for m in micro[a]["members"]], micro[a]["weights"])
            if not micro[a]["anchor_id"] and micro[b]["anchor_id"]:
                micro[a]["anchor_id"] = micro[b]["anchor_id"]
            micro.pop(b)

    # Stage 1.5: Cross-pose prototype bridge & clothing-assisted consolidation
    # Safely merges frontal + 3/4-profile clusters of the same actor without loosening global HAC.
    bridge_floor = max(0.32, core_threshold - 0.04)
    while len(micro) > 1:
        best_bridge: tuple[int, int] | None = None
        best_bridge_score = -1.0
        n_m = len(micro)
        for a in range(n_m):
            ca = micro[a]
            for b in range(a + 1, n_m):
                cb = micro[b]
                if ca["anchor_id"] and cb["anchor_id"] and ca["anchor_id"] != cb["anchor_id"]:
                    continue
                if ca["conflicts"] & cb["member_set"]:
                    continue
                c_sim = _cosine(ca["centroid"], cb["centroid"])
                if c_sim < bridge_floor:
                    continue
                ma = ca["members"][:24]
                mb = cb["members"][:24]
                if np is not None and S_np is not None:
                    cross = np.sort(S_np[np.ix_(ma, mb)].ravel())
                    top_k = cross[-min(3, cross.size) :]
                    top_cross = float(np.mean(top_k)) if top_k.size else c_sim
                    med_cross_b = float(np.median(cross)) if cross.size else c_sim
                else:
                    cross_py = sorted(
                        (_cosine(norm_tracks[ia]["vec"], norm_tracks[ib]["vec"]) for ia in ma for ib in mb),
                        reverse=True,
                    )
                    top_k_py = cross_py[: min(3, len(cross_py))]
                    top_cross = (sum(top_k_py) / len(top_k_py)) if top_k_py else c_sim
                    med_cross_b = cross_py[len(cross_py) // 2] if cross_py else c_sim

                # Cross-pose bridge is ONLY for merging a pose-shifted/profile cluster with
                # its frontal counterpart — never two already-frontal distinct actors.
                if is_high_dim and min(len(ma), len(mb)) >= 3:
                    if med_cross_b < 0.32:
                        continue
                    fa = sorted(norm_tracks[m]["frontal_score"] for m in ca["members"])
                    fb = sorted(norm_tracks[m]["frontal_score"] for m in cb["members"])
                    if fa[len(fa) // 2] >= 0.65 and fb[len(fb) // 2] >= 0.65 and c_sim < 0.44:
                        continue

                cloth_sim = _clothing_similarity(norm_tracks, ma, mb)
                prototype_bridge = top_cross >= (core_threshold + 0.02)
                clothing_bridge = (
                    (cloth_sim >= 0.82)
                    and (c_sim >= (max(bridge_floor, 0.36) if is_high_dim else bridge_floor))
                    and (top_cross >= core_threshold - 0.02)
                    and (not is_high_dim or med_cross_b >= 0.32)
                )
                if not (prototype_bridge or clothing_bridge):
                    continue
                # Verify clear margin over any third competing cluster for the smaller cluster
                smaller_idx, larger_idx = (a, b) if len(ca["members"]) <= len(cb["members"]) else (b, a)
                c_small = micro[smaller_idx]
                second_sim = -1.0
                for other_idx, c_other in enumerate(micro):
                    if other_idx in (smaller_idx, larger_idx):
                        continue
                    if c_small["conflicts"] & c_other["member_set"]:
                        continue
                    s_other = _cosine(c_small["centroid"], c_other["centroid"])
                    if s_other > second_sim:
                        second_sim = s_other
                if second_sim >= 0.0 and (c_sim - second_sim) < 0.05:
                    continue
                combined_score = 0.55 * top_cross + 0.45 * c_sim + (0.04 if clothing_bridge else 0.0)
                if combined_score > best_bridge_score:
                    best_bridge_score = combined_score
                    best_bridge = (a, b)
        if best_bridge is None:
            break
        a, b = best_bridge
        ca = micro[a]
        cb = micro[b]
        ca["members"].extend(cb["members"])
        ca["member_set"] |= cb["member_set"]
        ca["conflicts"] |= cb["conflicts"]
        if np is not None and "sum_vec" in ca and "sum_vec" in cb:
            ca["sum_vec"] = ca["sum_vec"] + cb["sum_vec"]
            norm_s = float(np.linalg.norm(ca["sum_vec"]))
            if norm_s > 1e-12:
                ca["centroid_np"] = ca["sum_vec"] / norm_s
                ca["centroid"] = ca["centroid_np"].tolist()
        else:
            ca["weights"].extend(cb["weights"])
            ca["centroid"] = _centroid([norm_tracks[m]["vec"] for m in ca["members"]], ca["weights"])
        if not ca["anchor_id"] and cb["anchor_id"]:
            ca["anchor_id"] = cb["anchor_id"]
        micro.pop(b)

    total_takes = len({t["group_id"] for t in norm_tracks if t["group_id"]})
    eff_min_takes = 1 if total_takes < 3 else min_core_takes

    core_clusters: list[dict[str, Any]] = []
    singleton_indices: list[int] = []
    for c in micro:
        takes = len({norm_tracks[m]["group_id"] for m in c["members"] if norm_tracks[m]["group_id"]})
        if c["anchor_id"]:
            core_clusters.append(c)
            continue
        if takes >= eff_min_takes:
            # Prevent low-norm non-face / hair / bowed-head detections from forming a
            # "trash-magnet" core cluster that vacuums up hundreds of weak frames in Stage 2.
            qnorms = sorted(
                float(norm_tracks[m]["quality_norm"])
                for m in c["members"]
                if norm_tracks[m]["quality_norm"] is not None
            )
            fronts = sorted(float(norm_tracks[m]["frontal_score"]) for m in c["members"])
            is_low_quality_magnet = False
            if qnorms:
                med_q = qnorms[len(qnorms) // 2]
                med_f = fronts[len(fronts) // 2] if fronts else 0.5
                if med_q < 17.5 or (med_q < 18.2 and med_f < 0.45):
                    is_low_quality_magnet = True
            if not is_low_quality_magnet:
                core_clusters.append(c)
                continue
        singleton_indices.extend(c["members"])

    # Stage 2: Margin-gated attachment of weak & singleton tracks to Core Actors; promote crisp cameos; drop junk
    dropped: list[int] = []
    cameo_clusters: list[dict[str, Any]] = []
    C_core_np = (
        np.stack([c["centroid_np"] for c in core_clusters], axis=0)
        if (np is not None and core_clusters and "centroid_np" in core_clusters[0])
        else None
    )
    for i in weak_indices + singleton_indices:
        tr = norm_tracks[i]
        c_i = conflict_with[i]
        is_degraded_weak = bool(tr["is_blurry"] or tr["is_occluded"] or tr["is_monochrome"])
        is_unreadable_head = bool(
            tr["quality_norm"] is not None and float(tr["quality_norm"]) < 14.0 and float(tr["frontal_score"]) < 0.25
        )
        req_thresh = attach_threshold + (0.04 if is_degraded_weak else 0.0)
        if is_unreadable_head:
            req_thresh = max(req_thresh, 0.50)
        # Hard centroid floor prevents an unrelated actor from being swallowed into
        # a large cluster via one or two noisy prototype frames (e.g. cos~0.18).
        min_centroid_sim = max(0.50 if is_unreadable_head else 0.28, req_thresh - 0.05)
        best_ci = -1
        best_s = -1.0
        second_s = -1.0
        if np is not None and C_core_np is not None and S_np is not None and V_np is not None:
            c_sims = C_core_np @ V_np[i]
            for ci_raw in np.argsort(-c_sims):
                ci = int(ci_raw)
                c_sim = float(c_sims[ci])
                if c_sim < min_centroid_sim:
                    break
                c = core_clusters[ci]
                m_idx = c["members"][:24]
                top_m = np.sort(S_np[i, m_idx])[-min(2, len(m_idx)) :]
                m_sim = float(np.mean(top_m)) if top_m.size else c_sim
                if c_i & c["member_set"]:
                    if not (c_sim >= conflict_override_sim and m_sim >= conflict_override_sim):
                        continue
                sim = 0.60 * c_sim + 0.40 * m_sim
                if sim > best_s:
                    second_s = best_s
                    best_s = sim
                    best_ci = ci
                elif sim > second_s:
                    second_s = sim
        else:
            for ci, c in enumerate(core_clusters):
                c_sim = _cosine(tr["vec"], c["centroid"])
                if c_sim < min_centroid_sim:
                    continue
                top_m = sorted((_cosine(tr["vec"], norm_tracks[m]["vec"]) for m in c["members"][:24]), reverse=True)[:2]
                m_sim = sum(top_m) / len(top_m) if top_m else c_sim
                if c_i & c["member_set"]:
                    if not (c_sim >= conflict_override_sim and m_sim >= conflict_override_sim):
                        continue
                sim = 0.60 * c_sim + 0.40 * m_sim
                if sim > best_s:
                    second_s = best_s
                    best_s = sim
                    best_ci = ci
                elif sim > second_s:
                    second_s = sim

        margin_ok = (second_s < 0.0) or ((best_s - second_s) >= 0.05)
        if best_ci >= 0 and best_s >= req_thresh and margin_ok:
            core_clusters[best_ci]["members"].append(i)
        else:
            qnorm = tr["quality_norm"]
            min_side = min(tr["bw"], tr["bh"])
            is_crisp_cameo = (
                (not tr["edge_clipped"])
                and (not tr["is_blurry"])
                and (not tr["is_monochrome"])
                and (not tr["is_eyes_closed"])
                and (not tr["is_occluded"])
                and min_side >= 36.0
                and (qnorm is None or qnorm >= 17.5)
                and tr["frontal_score"] >= 0.58
            )
            if is_crisp_cameo:
                cameo_clusters.append({"members": [i], "centroid": tr["vec"], "anchor_id": None})
            else:
                dropped.append(tr["orig_idx"])

    final_clusters = core_clusters + cameo_clusters
    final_clusters.sort(
        key=lambda c: (
            -len({norm_tracks[m]["group_id"] for m in c["members"] if norm_tracks[m]["group_id"]}),
            -len(c["members"]),
        )
    )
    return {
        "clusters": [
            {
                "anchor_id": c.get("anchor_id"),
                "track_indices": [norm_tracks[m]["orig_idx"] for m in c["members"]],
                "centroid": c["centroid"],
            }
            for c in final_clusters
        ],
        "dropped_indices": dropped,
    }


__all__ = [
    "ARCFACE_112_DST",
    "AdaFaceEmbedder",
    "ArcFaceEmbedder",
    "SCRFDDetector",
    "align_face_112",
    "build_camera_face_tracks",
    "cluster_face_tracks",
    "create_face_detector",
    "extract_local_burst_frames",
    "extract_upper_body_descriptor",
    "extract_video_track_frames",
]
