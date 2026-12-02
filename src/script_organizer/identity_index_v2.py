from __future__ import annotations

import hashlib
import os
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

from .identity_index_legacy import (
    FaceEmbeddingProvider as _LegacyFaceProvider,
    IdentityIndexer as _LegacyIndexer,
    SpeakerEmbeddingProvider as _LegacySpeakerProvider,
    _decode_embedding,
    _normalize,
    _threshold,
)
from .identity_rescue import apply_identity_rescue
from .identity_runtime import (
    FACE_DETECTOR,
    FACE_RECOGNIZER,
    SPEAKER_EMBEDDER,
    SPEAKER_SEGMENTER,
    IdentityRuntime,
)
from .device_runtime_settings import load_project_intelligence_settings
from .face_quality import (
    INDEX_BLUR_DROP_THRESHOLD,
    compute_centered_portrait_crop,
    detect_occluded_faces,
    face_frontal_score,
    face_image_metrics,
    face_observation_rank,
)
from .face_video_engine import (
    SCRFDDetector,
    align_face_112,
    build_camera_face_tracks,
    extract_local_burst_frames,
    extract_upper_body_descriptor,
    extract_video_track_frames,
)
from .local_intelligence_profiles import identity_profile
from .perception_index import _default_extract_frames


def _integer(name: str, default: int, lower: int, upper: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        value = default
    return max(lower, min(upper, value))


def _cosine(left: list[float], right: list[float]) -> float:
    if not left or len(left) != len(right):
        return -1.0
    return float(sum(a * b for a, b in zip(left, right)))


def _centroid(vectors: list[list[float]]) -> list[float]:
    if not vectors:
        return []
    width = len(vectors[0])
    if any(len(vector) != width for vector in vectors):
        return []
    return _normalize(
        [sum(vector[index] for vector in vectors) / len(vectors) for index in range(width)]
    )


class FaceEmbeddingProvider(_LegacyFaceProvider):
    """Sparse per-camera face tracks; output stays anonymous until App review."""

    def __init__(self, profile: dict[str, Any] | None = None) -> None:
        super().__init__()
        profile = profile or {}
        self.track_threshold = float(profile.get(
            "face_track_threshold",
            _threshold("MIRRORORDER_FACE_TRACK_THRESHOLD", 0.50, 0.30, 0.90),
        ))
        raw_det_threshold = float(profile.get("face_detection_threshold", 0.80))
        if isinstance(self.detector, SCRFDDetector):
            # SCRFD-10G confidence scores sit lower than YuNet (0.55..0.88 on real faces).
            self.detection_threshold = max(0.48, min(0.65, raw_det_threshold - 0.24))
        else:
            self.detection_threshold = raw_det_threshold
        self.min_face_sharpness = float(profile.get("face_min_sharpness", INDEX_BLUR_DROP_THRESHOLD))
        if hasattr(self.detector, "setScoreThreshold"):
            self.detector.setScoreThreshold(self.detection_threshold)

    def _detect_frame(self, frame: dict[str, Any]) -> list[dict[str, Any]]:
        path = Path(str(frame.get("path", "")))
        image = self.cv.imread(str(path))
        if image is None or image.size == 0:
            return []
        height, width = image.shape[:2]
        self.detector.setInputSize((width, height))
        _retval, faces = self.detector.detect(image)
        if faces is None:
            return []
        result = []
        for face_index, face in enumerate(faces):
            confidence = float(face[-1])
            min_side = min(float(face[2]), float(face[3]))
            # Wide-shot actors in 720p vertical frames sit around 28-40px; allow
            # them when detector confidence is high (>= 0.70) while keeping 42px
            # for lower-confidence detections.
            min_allowed_side = 28.0 if confidence >= 0.70 else 42.0
            if confidence < self.detection_threshold or min_side < min_allowed_side:
                continue
            bbox = [float(value) for value in face[:4]]
            landmarks = [float(value) for value in face[4:14]]
            metrics = face_image_metrics(image, bbox, landmarks=landmarks)
            sharpness = metrics.get("sharpness")
            if (
                self.min_face_sharpness > 0
                and isinstance(sharpness, (int, float))
                and float(sharpness) < self.min_face_sharpness
            ):
                continue
            _, _, _, _, edge_clipped = compute_centered_portrait_crop(width, height, bbox)
            clothing_hist = extract_upper_body_descriptor(image, bbox)
            result.append(
                {
                    "raw_face": face,
                    "confidence": confidence,
                    "bbox": bbox,
                    "landmarks": landmarks,
                    "frontal_score": face_frontal_score(landmarks, bbox),
                    "edge_clipped": edge_clipped,
                    "frame_width": width,
                    "frame_height": height,
                    **({"clothing_hist": clothing_hist} if clothing_hist else {}),
                    **metrics,
                    "face_index": face_index,
                    "source_time": float(frame.get("source_time", 0) or 0),
                    "frame": frame,
                }
            )
        detect_occluded_faces(result)
        return result

    def _embed_detection(self, frame: dict[str, Any], det: dict[str, Any], *, image: Any = None) -> tuple[list[float], float]:
        if image is None:
            image = self.cv.imread(str(frame.get("path", "")))
        if image is None or getattr(image, "size", 0) == 0:
            return [], 0.0
        embedder = getattr(self, "embedder", None)
        if embedder is not None:
            aligned = align_face_112(image, det.get("landmarks"))
            if aligned is None:
                return [], 0.0
            try:
                return embedder.embed(aligned)
            except Exception:
                return [], 0.0
        recognizer = getattr(self, "recognizer", None)
        if recognizer is not None:
            try:
                aligned = recognizer.alignCrop(image, det["raw_face"])
                raw = recognizer.feature(aligned).flatten().astype(self.np.float32)
                return _normalize(raw.tolist()), 18.0
            except Exception:
                return [], 0.0
        return [], 0.0

    def _detections(self, frame: dict[str, Any]) -> list[dict[str, Any]]:
        path = Path(str(frame.get("path", "")))
        image = self.cv.imread(str(path))
        if image is None or image.size == 0:
            return []
        dets = self._detect_frame(frame)
        result = []
        for det in dets:
            vector, qnorm = self._embed_detection(frame, det, image=image)
            if not vector:
                continue
            item = {k: v for k, v in det.items() if k != "raw_face"}
            item["embedding"] = vector
            if qnorm > 0:
                item["quality_norm"] = qnorm
            result.append(item)
        return result

    def _write_face_crop(self, frame: dict[str, Any], bbox: list[float], face_index: int) -> str:
        """Persist a padded face crop for human labeling, never a full frame."""

        source = Path(str(frame.get("path", "") or ""))
        crop_root = Path(str(frame.get("face_crop_dir", "") or ""))
        if not source.is_file() or not crop_root:
            return ""
        image = self.cv.imread(str(source))
        if image is None or image.size == 0 or len(bbox) < 4:
            return ""
        height, width = image.shape[:2]
        left, top, right, bottom, _ = compute_centered_portrait_crop(width, height, bbox)
        if right - left < 24 or bottom - top < 24:
            return ""
        crop = image[top:bottom, left:right]
        if crop.size == 0:
            return ""
        digest = hashlib.sha1(
            (
                f"{source}|{frame.get('source_time', 0)}|"
                f"{left}:{top}:{right}:{bottom}|{face_index}"
            ).encode("utf-8")
        ).hexdigest()[:16]
        target = crop_root / f"face-{digest}.jpg"
        try:
            crop_root.mkdir(parents=True, exist_ok=True)
            if not target.is_file() or target.stat().st_size == 0:
                if not self.cv.imwrite(str(target), crop):
                    return ""
        except OSError:
            return ""
        return str(target)

    def _refine_track_burst(self, frame: dict[str, Any], det: dict[str, Any]) -> list[dict[str, Any]]:
        media_path = str(frame.get("media_path", "") or "").strip()
        if not media_path:
            return []
        frame_path = Path(str(frame.get("path", "") or ""))
        burst_dir = frame_path.parent / "bursts" if frame_path.parent else None
        if burst_dir is None:
            return []
        return extract_local_burst_frames(
            media_path,
            float(det.get("source_time", frame.get("source_time", 0)) or 0),
            burst_dir,
            camera=str(frame.get("camera", "") or ""),
            clip_id=str(frame.get("clip_id", "") or ""),
            face_crop_dir=str(frame.get("face_crop_dir", "") or ""),
        )

    def extract_with_metadata(self, frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return build_camera_face_tracks(
            frames,
            detect_fn=self._detect_frame,
            embed_fn=self._embed_detection,
            write_crop_fn=self._write_face_crop,
            model_name=FACE_RECOGNIZER.name,
            best_k=5,
            refine_burst_fn=self._refine_track_burst,
        )


class SpeakerEmbeddingProvider(_LegacySpeakerProvider):
    """Offline speaker-turn segmentation plus cross-Take voice clustering."""

    def __init__(self, profile: dict[str, Any] | None = None) -> None:
        super().__init__()
        profile = profile or {}
        models = IdentityRuntime.ensure_models("speaker")
        import sherpa_onnx

        diarization_type = getattr(sherpa_onnx, "OfflineSpeakerDiarization", None)
        if diarization_type is None:
            raise RuntimeError("当前 sherpa-onnx wheel 未包含 speaker diarization")
        provider = os.environ.get("MIRRORORDER_SPEAKER_PROVIDER", "cpu").strip() or "cpu"
        threads = _integer("MIRRORORDER_SPEAKER_THREADS", 2, 1, 4)
        embedding = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=str(models[SPEAKER_EMBEDDER.filename]),
            num_threads=threads,
            debug=False,
            provider=provider,
        )
        config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
            segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
                pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                    model=str(models[SPEAKER_SEGMENTER.filename])
                )
            ),
            embedding=embedding,
            clustering=sherpa_onnx.FastClusteringConfig(
                num_clusters=-1,
                threshold=float(profile.get(
                    "diarization_threshold",
                    _threshold("MIRRORORDER_DIARIZATION_THRESHOLD", 0.50, 0.25, 0.90),
                )),
            ),
            min_duration_on=0.30,
            min_duration_off=0.35,
        )
        if not config.validate():
            raise RuntimeError("speaker diarization 配置无效")
        self.diarizer = diarization_type(config)
        self.sample_rate = int(self.diarizer.sample_rate)

    def _audio_window(self, media_path: str, start: float, end: float) -> Any:
        duration = max(0.0, float(end) - float(start))
        if duration < 0.35:
            return None
        completed = subprocess.run(
            [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-ss", f"{max(0.0, start):.3f}", "-i", media_path,
                "-t", f"{duration:.3f}", "-vn", "-ac", "1", "-ar", str(self.sample_rate),
                "-f", "f32le", "pipe:1",
            ],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=max(45, min(180, int(duration * 2 + 30))),
        )
        samples = self.np.frombuffer(completed.stdout, dtype="<f4").astype(self.np.float32, copy=False)
        return self.np.ascontiguousarray(samples) if samples.size else None

    def _embedding_for_samples(self, samples: Any) -> list[float]:
        if samples is None or len(samples) < int(self.sample_rate * 0.50):
            return []
        rms = float(self.np.sqrt(self.np.mean(samples * samples)))
        if rms < 0.003:
            return []
        stream = self.extractor.create_stream()
        stream.accept_waveform(sample_rate=self.sample_rate, waveform=samples)
        stream.input_finished()
        if not self.extractor.is_ready(stream):
            return []
        return _normalize(list(self.extractor.compute(stream)))

    @staticmethod
    def _text_for(start: float, end: float, ranges: list[dict[str, Any]]) -> str:
        texts = []
        for item in ranges:
            left = float(item.get("start", 0) or 0)
            right = float(item.get("end", left) or left)
            if min(end, right) - max(start, left) > 0.05:
                text = str(item.get("text", "") or "").strip()
                if text:
                    texts.append(text)
        return " ".join(texts)[:600]

    def extract_diarized(
        self,
        media_path: str,
        start: float,
        end: float,
        transcript_ranges: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        result = []
        cursor = max(0.0, float(start))
        upper = max(cursor, float(end))
        while cursor < upper - 0.35:
            chunk_end = min(upper, cursor + 120.0)
            try:
                samples = self._audio_window(media_path, cursor, chunk_end)
                if samples is None:
                    cursor = chunk_end
                    continue
                segments = self.diarizer.process(samples).sort_by_start_time()
            except (OSError, subprocess.SubprocessError, RuntimeError):
                cursor = chunk_end
                continue
            sample_seconds = float(len(samples)) / self.sample_rate
            for segment in segments:
                local_start = max(0.0, float(segment.start))
                local_end = min(sample_seconds, float(segment.end))
                if local_end - local_start < 0.50:
                    continue
                first = int(local_start * self.sample_rate)
                last = int(local_end * self.sample_rate)
                vector = self._embedding_for_samples(self.np.ascontiguousarray(samples[first:last]))
                if not vector:
                    continue
                absolute_start = cursor + local_start
                absolute_end = cursor + local_end
                result.append(
                    {
                        "embedding": vector,
                        "confidence": 1.0,
                        "start": absolute_start,
                        "end": absolute_end,
                        "metadata": {
                            "source": "sherpa-offline-diarization",
                            "local_speaker": int(segment.speaker),
                            "text": self._text_for(absolute_start, absolute_end, transcript_ranges),
                            "segmentation_model": SPEAKER_SEGMENTER.name,
                            "embedding_model": SPEAKER_EMBEDDER.name,
                        },
                    }
                )
            cursor = chunk_end
        return result


class IdentityIndexer(_LegacyIndexer):
    """Incremental anonymous person tracks + speaker turns over local media."""

    def __init__(self, *args: Any, frame_extractor: Any | None = None, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.identity_profile_id, self.identity_profile = identity_profile(
            load_project_intelligence_settings(self.workspace_id, self.project_id).get("identity_matching_profile")
        )
        self.face_threshold = float(self.identity_profile["face_cluster_threshold"])
        self.speaker_threshold = float(self.identity_profile["speaker_cluster_threshold"])
        self.frame_extractor = frame_extractor or extract_video_track_frames
        self.frames_per_camera = int(self.identity_profile["face_frames_per_camera"])

    def _members(self, group: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
        priority = {camera: index for index, camera in enumerate(self.config.asr_camera_priority)}
        members = [item for item in group.get("members", []) if isinstance(item, dict)]
        members.sort(
            key=lambda item: (
                priority.get(str(item.get("camera", "")), 999),
                -float(item.get("duration", 0) or 0),
                str(item.get("name", "")),
            )
        )
        result = []
        cameras = set()
        for member in members:
            camera = str(member.get("camera", "") or "?")
            if camera in cameras:
                continue
            path = self.media_store.resolve(self.workspace_id, self.project_id, member)
            if path:
                cameras.add(camera)
                result.append((member, path))
        return result[:4]

    def _preferred_member(self, group: dict[str, Any]) -> tuple[dict[str, Any], str] | None:
        rows = self._members(group)
        return rows[0] if rows else None

    def _face_frame_rows(self, group: dict[str, Any]) -> list[dict[str, Any]]:
        group_id = str(group.get("group_id", ""))
        rows = []
        members = self._members(group)

        def _extract_member(item: tuple[dict[str, Any], str]) -> list[dict[str, Any]]:
            member, media_path = item
            camera = str(member.get("camera", "") or "?")
            source_start = float(member.get("source_start", 0) or 0)
            source_end = (
                float(member["source_end"])
                if member.get("source_end") is not None
                else source_start + float(member.get("duration", 0) or 0)
            )
            clip_id = str(member.get("clip_id", "") or "")
            digest = hashlib.sha1(
                f"{group_id}|{clip_id}|face-v6-dense|{self.frames_per_camera}".encode("utf-8")
            ).hexdigest()[:12]
            out: list[dict[str, Any]] = []
            for f_item in self.frame_extractor(
                media_path,
                source_start,
                source_end,
                self.frames_per_camera,
                self.identity_frame_root / group_id / camera / digest,
            ):
                path = Path(str(f_item.get("path", "")))
                if path.is_file():
                    out.append(
                        {
                            "path": str(path),
                            "source_time": float(f_item.get("source_time", source_start) or source_start),
                            "camera": camera,
                            "clip_id": clip_id,
                            "media_path": media_path,
                            "face_crop_dir": str(
                                self.identity_frame_root / group_id / camera / digest / "faces"
                            ),
                        }
                    )
            return out

        if len(members) > 1:
            from concurrent.futures import ThreadPoolExecutor

            with ThreadPoolExecutor(max_workers=min(4, len(members))) as pool:
                for batch in pool.map(_extract_member, members):
                    rows.extend(batch)
        elif members:
            rows.extend(_extract_member(members[0]))
        if not rows:
            for item in self.database.frames(self.project_id, group_id):
                path = Path(str(item.get("path", "")))
                if path.is_file():
                    rows.append(
                        {
                            "path": str(path),
                            "source_time": float(item.get("source_time", 0) or 0),
                            "camera": str(item.get("camera", "") or "?"),
                            "clip_id": str(item.get("clip_id", "") or ""),
                            "face_crop_dir": str(
                                self.identity_frame_root
                                / group_id
                                / str(item.get("camera", "") or "?")
                                / "existing-faces"
                            ),
                        }
                    )
        unique = {str(row["path"]): row for row in rows}
        rows = sorted(
            unique.values(),
            key=lambda item: (
                str(item.get("camera", "")),
                float(item.get("source_time", 0) or 0),
            ),
        )
        selected: list[dict[str, Any]] = []
        per_camera: defaultdict[str, int] = defaultdict(int)
        max_per_camera = max(48, self.frames_per_camera * 3)
        for row in rows:
            camera = str(row.get("camera", "") or "?")
            if per_camera[camera] >= max_per_camera:
                continue
            selected.append(row)
            per_camera[camera] += 1
        return selected[: max(64, max_per_camera * 4)]

    def _existing_clusters(self, kind: str, exclude_group_id: str) -> dict[str, list[list[float]]]:
        clusters: dict[str, list[list[float]]] = defaultdict(list)
        with self.database.connection() as connection:
            rows = connection.execute(
                """
                SELECT o.identity_id, o.embedding
                FROM identity_observations AS o
                LEFT JOIN identities AS i
                  ON i.project_id=o.project_id AND i.identity_id=o.identity_id
                WHERE o.project_id=? AND o.kind=? AND o.identity_id IS NOT NULL
                  AND (
                    o.group_id<>?
                    OR COALESCE(json_extract(i.metadata_json, '$.human_confirmed'), 0)=1
                  )
                """,
                (self.project_id, kind, exclude_group_id),
            ).fetchall()
        for row in rows:
            identity_id = str(row["identity_id"] or "")
            vector = _normalize(_decode_embedding(row["embedding"]))
            if identity_id and vector:
                clusters[identity_id].append(vector)
        return clusters

    @staticmethod
    def _observation_is_confident(observation: dict[str, Any]) -> bool:
        meta = observation.get("metadata") if isinstance(observation.get("metadata"), dict) else {}
        if isinstance(meta.get("track_confident"), bool):
            return bool(meta["track_confident"])
        if bool(meta.get("is_occluded")) or bool(meta.get("is_blurry")) or bool(meta.get("is_eyes_closed")):
            return False
        if bool(meta.get("edge_clipped")):
            return False
        return float(observation.get("confidence", 0) or 0) >= 0.85

    def _prune_group_frame_cache(
        self,
        group_id: str,
        observations: list[dict[str, Any]],
    ) -> dict[str, int]:
        """Remove temporary full-frame JPEGs once a Take is indexed, keeping only crops and uncertain anchors."""
        group_dir = self.identity_frame_root / str(group_id)
        if not group_dir.is_dir() or group_dir.is_symlink():
            return {"pruned_files": 0, "pruned_bytes": 0}
        try:
            root_resolved = self.identity_frame_root.resolve()
            group_resolved = group_dir.resolve()
            if not group_resolved.is_relative_to(root_resolved):
                return {"pruned_files": 0, "pruned_bytes": 0}
        except OSError:
            return {"pruned_files": 0, "pruned_bytes": 0}

        keep_raw_frames: set[Path] = set()
        for obs in observations:
            if self._observation_is_confident(obs):
                continue
            meta = obs.get("metadata") if isinstance(obs.get("metadata"), dict) else {}
            src = str(meta.get("source_frame_path", meta.get("frame_path", "")) or "").strip()
            if src:
                try:
                    keep_raw_frames.add(Path(src).resolve())
                except OSError:
                    pass

        pruned_files = 0
        pruned_bytes = 0
        for dirpath, _dirnames, filenames in os.walk(group_dir, topdown=False, followlinks=False):
            current = Path(dirpath)
            if current.name in {"faces", "existing-faces"}:
                continue
            for name in filenames:
                if not name.lower().endswith((".jpg", ".jpeg", ".png")):
                    continue
                candidate = current / name
                if candidate.is_symlink():
                    continue
                try:
                    resolved = candidate.resolve()
                    if not resolved.is_relative_to(root_resolved):
                        continue
                    if resolved in keep_raw_frames:
                        continue
                    size = candidate.stat().st_size
                    candidate.unlink(missing_ok=True)
                    pruned_files += 1
                    pruned_bytes += size
                except OSError:
                    continue
            if current != group_dir:
                try:
                    if not any(current.iterdir()):
                        current.rmdir()
                except OSError:
                    pass
        return {"pruned_files": pruned_files, "pruned_bytes": pruned_bytes}

    def _run_face(self, group: dict[str, Any]) -> int:
        group_id = str(group.get("group_id", ""))
        rows = self._face_frame_rows(group)
        if not rows:
            return 0
        provider = self.face_provider
        if provider is None:
            raise RuntimeError("人脸轨迹 provider 未初始化")
        if hasattr(provider, "extract_with_metadata"):
            observations = provider.extract_with_metadata(rows)
        else:
            observations = provider.extract([Path(str(row["path"])) for row in rows])
        preferred = self._preferred_member(group)
        clip_id = str(preferred[0].get("clip_id", "") or "") if preferred else ""
        written = self._assign(
            "face", group_id, observations,
            clip_id=clip_id, threshold=self.face_threshold,
        )
        try:
            self._prune_group_frame_cache(group_id, observations)
        except Exception:
            pass
        return written

    def _run_speaker(self, group: dict[str, Any]) -> int:
        selected = self._preferred_member(group)
        if selected is None:
            return 0
        member, media_path = selected
        ranges = self._speaker_ranges(member, media_path)
        if not ranges:
            return 0
        provider = self.speaker_provider
        if provider is None:
            raise RuntimeError("说话人分段 provider 未初始化")
        lower = float(member.get("source_start", 0) or 0)
        upper = (
            float(member["source_end"])
            if member.get("source_end") is not None
            else lower + float(member.get("duration", 0) or 0)
        )
        if hasattr(provider, "extract_diarized"):
            observations = provider.extract_diarized(media_path, lower, upper, ranges)
            if not observations:
                observations = provider.extract(media_path, ranges[:3])
        else:
            observations = provider.extract(media_path, ranges[:3])
        return self._assign(
            "speaker", str(group.get("group_id", "")), observations,
            clip_id=str(member.get("clip_id", "") or ""), threshold=self.speaker_threshold,
        )

    def _state_version(self, kind: str) -> str:
        if kind == "face":
            return (
                # v3 adds persisted padded face crops for the human labeling
                # surface. Existing full-frame-only observations must be
                # rebuilt before they can be safely displayed as identities.
                "face-v3|" + FACE_DETECTOR.sha256[:12] + "|" + FACE_RECOGNIZER.sha256[:12]
                + f"|{self.identity_profile_id}|{self.face_threshold:.3f}|{self.frames_per_camera}"
            )
        return (
            "speaker-v2|" + SPEAKER_SEGMENTER.sha256[:12] + "|" + SPEAKER_EMBEDDER.sha256[:12]
            + f"|{self.identity_profile_id}|{self.speaker_threshold:.3f}"
        )

    def run(self, kind: str, **kwargs: Any) -> dict[str, Any]:
        if kind == "face" and self.face_provider is None:
            self.face_provider = FaceEmbeddingProvider(self.identity_profile)
        if kind == "speaker" and self.speaker_provider is None:
            self.speaker_provider = SpeakerEmbeddingProvider(self.identity_profile)
        result = super().run(kind, **kwargs)
        if int(result.get("observations", 0) or 0) > 0:
            try:
                apply_identity_rescue(self.config)
            except Exception:
                pass
        return result
