from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .identity_index_legacy import _decode_embedding, _encode_embedding, _normalize
from .identity_index_v2 import (
    FACE_DETECTOR,
    FACE_RECOGNIZER,
    SPEAKER_EMBEDDER,
    SPEAKER_SEGMENTER,
    FaceEmbeddingProvider,
    IdentityIndexer as _IdentityIndexerV2,
    SpeakerEmbeddingProvider,
    _centroid,
    _cosine,
)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json_object(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    try:
        decoded = json.loads(str(value or "{}"))
    except (TypeError, ValueError):
        return {}
    return dict(decoded) if isinstance(decoded, dict) else {}


def _prototype_similarity(vector: list[float], vectors: list[list[float]]) -> float:
    """Compare against both the cluster centre and real observed prototypes.

    Face embeddings are sensitive to yaw, focal length and crop scale. A single
    centroid is therefore a poor representation of an actor observed by several
    cameras. The nearest real prototype keeps a strong side-profile / camera
    view from being averaged away, while the small guard below prevents a
    malformed vector from turning into a match.
    """

    if not vector or not vectors:
        return -1.0
    centre = _centroid(vectors)
    centroid_score = _cosine(vector, centre) if centre else -1.0
    prototype_scores = sorted((_cosine(vector, item) for item in vectors), reverse=True)
    nearest = prototype_scores[0] if prototype_scores else -1.0
    if nearest < -0.5:
        return centroid_score
    # Keep the nearest real face almost intact. The 0.01 guard means a lone
    # prototype still has to clear the configured profile threshold itself.
    prototype_score = nearest - 0.01
    if len(prototype_scores) >= 2:
        supported = sum(prototype_scores[: min(3, len(prototype_scores))]) / min(3, len(prototype_scores))
        prototype_score = max(prototype_score, 0.78 * nearest + 0.22 * supported)
    return max(centroid_score, prototype_score)


def _pair_similarity(left: list[list[float]], right: list[list[float]]) -> tuple[float, float, float]:
    if not left or not right:
        return -1.0, -1.0, -1.0
    left_centre = _centroid(left)
    right_centre = _centroid(right)
    centroid_score = _cosine(left_centre, right_centre) if left_centre and right_centre else -1.0
    cross = sorted((_cosine(a, b) for a in left for b in right), reverse=True)
    nearest = cross[0] if cross else -1.0
    support = sum(cross[: min(4, len(cross))]) / min(4, len(cross)) if cross else -1.0
    # Consolidation is deliberately stricter than assignment. One close frame
    # is useful, but a cluster pair also needs broader support.
    score = max(centroid_score, 0.68 * nearest + 0.32 * support)
    return score, nearest, centroid_score


class IdentityIndexer(_IdentityIndexerV2):
    """Identity indexing with durable human reuse and anti-fragmentation faces.

    Human-confirmed actor/speaker clusters are sticky. Automatic face clusters
    use real prototypes as well as centroids, then run a conservative local
    consolidation pass. No biometric data leaves the device-local database.
    """

    def _fully_human_labeled(self, kind: str, group_id: str) -> bool:
        if kind in {"face", "speaker"} and not super()._already_indexed(kind, group_id):
            return False
        with self.database.connection() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(
                         CASE WHEN COALESCE(json_extract(i.metadata_json, '$.human_confirmed'), 0)=1
                              THEN 1 ELSE 0 END
                       ) AS confirmed
                FROM identity_observations AS o
                LEFT JOIN identities AS i
                  ON i.project_id=o.project_id AND i.identity_id=o.identity_id
                WHERE o.project_id=? AND o.group_id=? AND o.kind=?
                """,
                (self.project_id, str(group_id), kind),
            ).fetchone()
        if row is None:
            return False
        total = int(row["total"] or 0)
        confirmed = int(row["confirmed"] or 0)
        return total > 0 and confirmed == total

    def _already_indexed(self, kind: str, group_id: str) -> bool:
        if self._fully_human_labeled(kind, group_id):
            return True
        return super()._already_indexed(kind, group_id)

    def _state_version(self, kind: str) -> str:
        if kind == "face":
            return (
                "face-v6-adaface-tracks|" + FACE_DETECTOR.sha256[:12] + "|" + FACE_RECOGNIZER.sha256[:12]
                + f"|{self.identity_profile_id}|{self.face_threshold:.3f}|{self.frames_per_camera}|scrfd-ort-w600k-tta"
            )
        return (
            "speaker-v3-global|" + SPEAKER_SEGMENTER.sha256[:12] + "|" + SPEAKER_EMBEDDER.sha256[:12]
            + f"|{self.identity_profile_id}|{self.speaker_threshold:.3f}"
        )

    def _next_candidate_number(self, kind: str, connection: Any | None = None) -> int:
        prefix = "人物候选 " if kind == "face" else "声音候选 "
        pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$")

        def _scan(conn: Any) -> int:
            rows = conn.execute(
                "SELECT label FROM identities WHERE project_id=? AND kind=?",
                (self.project_id, kind),
            ).fetchall()
            max_num = 0
            for r in rows:
                m = pattern.match(str(r["label"] or "").strip())
                if m:
                    max_num = max(max_num, int(m.group(1)))
            return max(max_num, len(rows)) + 1

        if connection is not None:
            return _scan(connection)
        with self.database.connection() as conn:
            return _scan(conn)

    def _deduplicate_auto_labels(self, kind: str, connection: Any) -> None:
        """Ensure unconfirmed auto-clustered identities never share duplicate labels."""
        prefix = "人物候选 " if kind == "face" else "声音候选 "
        pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$")
        rows = connection.execute(
            """
            SELECT i.identity_id, i.label, i.metadata_json,
                   COUNT(o.observation_id) AS obs_cnt
            FROM identities AS i
            LEFT JOIN identity_observations AS o
              ON o.project_id=i.project_id AND o.identity_id=i.identity_id
            WHERE i.project_id=? AND i.kind=?
            GROUP BY i.identity_id
            ORDER BY obs_cnt DESC, i.created_at, i.identity_id
            """,
            (self.project_id, kind),
        ).fetchall()
        max_num = 0
        for r in rows:
            m = pattern.match(str(r["label"] or "").strip())
            if m:
                max_num = max(max_num, int(m.group(1)))
        seen_labels: set[str] = set()
        now = _now()
        for r in rows:
            lbl = str(r["label"] or "").strip()
            if not lbl:
                continue
            meta = _json_object(r["metadata_json"])
            if bool(meta.get("human_confirmed")):
                seen_labels.add(lbl)
                continue
            if lbl in seen_labels and pattern.match(lbl):
                max_num += 1
                new_lbl = f"{prefix}{max_num:02d}"
                connection.execute(
                    "UPDATE identities SET label=?, updated_at=? WHERE project_id=? AND identity_id=?",
                    (new_lbl, now, self.project_id, str(r["identity_id"])),
                )
                seen_labels.add(new_lbl)
            else:
                seen_labels.add(lbl)

    def _assign(
        self,
        kind: str,
        group_id: str,
        observations: list[dict[str, Any]],
        *,
        clip_id: str,
        threshold: float,
    ) -> int:
        clusters = self._existing_clusters(kind, group_id)
        with self.database.connection() as connection:
            connection.execute(
                "DELETE FROM identity_observations WHERE project_id=? AND group_id=? AND kind=?",
                (self.project_id, group_id, kind),
            )
            connection.commit()

        next_num = self._next_candidate_number(kind)
        written = 0
        assigned_in_camera: dict[str, set[str]] = {}
        for observation in observations:
            vector = _normalize(observation.get("embedding", []))
            if not vector:
                continue
            obs_meta = observation.get("metadata") if isinstance(observation.get("metadata"), dict) else {}
            cam = str(obs_meta.get("camera", "") or "?")
            cam_used = assigned_in_camera.setdefault(cam, set())

            best_id = ""
            best_score = -1.0
            centroid_floor = max(0.32, float(threshold) - 0.04)
            is_high_dim = len(vector) >= 256
            cam_override = 0.66 if is_high_dim else 0.78
            for identity_id, vectors in clusters.items():
                if kind == "face":
                    centre = _centroid(vectors)
                    cent_sim = _cosine(vector, centre) if centre else -1.0
                    if cent_sim < centroid_floor:
                        continue
                    score = _prototype_similarity(vector, vectors)
                    if identity_id in cam_used and cent_sim < cam_override:
                        continue
                else:
                    score = _cosine(vector, _centroid(vectors))
                if score > best_score:
                    best_id, best_score = identity_id, score

            if not best_id or best_score < threshold:
                digest = hashlib.sha1(_encode_embedding(vector)).hexdigest()[:18]
                best_id = f"{kind}_{digest}"
                if best_id not in clusters:
                    if not self._identity_exists(best_id, kind):
                        label = ("人物候选 " if kind == "face" else "声音候选 ") + f"{next_num:02d}"
                        next_num += 1
                        self.database.upsert_identity(
                            self.project_id,
                            identity_id=best_id,
                            kind=kind,
                            label=label,
                            metadata={
                                "auto_cluster": True,
                                "threshold": threshold,
                                "matching": "prototype+centroid" if kind == "face" else "centroid",
                            },
                        )
                    clusters[best_id] = []
                best_score = 1.0

            clusters.setdefault(best_id, []).append(vector)
            cam_used.add(best_id)
            metadata = dict(obs_meta)
            metadata["cluster_similarity"] = max(0.0, min(1.0, best_score))
            metadata["cluster_matching"] = "prototype+centroid" if kind == "face" else "centroid"
            source_clip_id = str(
                observation.get("clip_id", "")
                or metadata.get("clip_id", "")
                or clip_id
                or ""
            )
            self.database.add_identity_observation(
                self.project_id,
                group_id,
                kind=kind,
                clip_id=source_clip_id,
                start=float(observation.get("start", 0) or 0),
                end=float(observation.get("end", 0) or 0),
                confidence=float(observation.get("confidence", 0) or 0),
                identity_id=best_id,
                embedding=_encode_embedding(vector),
                metadata=metadata,
            )
            written += 1
        return written

    def _face_cluster_snapshot(self) -> dict[str, dict[str, Any]]:
        clusters: dict[str, dict[str, Any]] = {}
        with self.database.connection() as connection:
            identities = connection.execute(
                """
                SELECT identity_id, label, role_name, metadata_json, created_at
                FROM identities
                WHERE project_id=? AND kind='face'
                """,
                (self.project_id,),
            ).fetchall()
            observations = connection.execute(
                """
                SELECT identity_id, group_id, embedding, metadata_json
                FROM identity_observations
                WHERE project_id=? AND kind='face' AND identity_id IS NOT NULL
                """,
                (self.project_id,),
            ).fetchall()
        for row in identities:
            identity_id = str(row["identity_id"] or "")
            if not identity_id:
                continue
            metadata = _json_object(row["metadata_json"])
            clusters[identity_id] = {
                "identity_id": identity_id,
                "label": str(row["label"] or ""),
                "role_name": str(row["role_name"] or ""),
                "metadata": metadata,
                "confirmed": bool(metadata.get("human_confirmed")),
                "created_at": str(row["created_at"] or ""),
                "vectors": [],
                "presence": set(),
            }
        for row in observations:
            identity_id = str(row["identity_id"] or "")
            cluster = clusters.get(identity_id)
            if cluster is None:
                continue
            vector = _normalize(_decode_embedding(row["embedding"]))
            if vector:
                cluster["vectors"].append(vector)
            metadata = _json_object(row["metadata_json"])
            group_id = str(row["group_id"] or "")
            camera = str(metadata.get("camera", "") or "?")
            if group_id:
                cluster["presence"].add((group_id, camera))
        return {key: value for key, value in clusters.items() if value["vectors"]}

    @staticmethod
    def _same_camera_cooccurrence(left: dict[str, Any], right: dict[str, Any]) -> bool:
        return bool(set(left.get("presence", set())) & set(right.get("presence", set())))

    def _merge_face_cluster(self, target: str, source: str) -> None:
        if not target or not source or target == source:
            return
        with self.database.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE identity_observations SET identity_id=?
                WHERE project_id=? AND identity_id=? AND kind='face'
                """,
                (target, self.project_id, source),
            )
            connection.execute(
                "DELETE FROM identities WHERE project_id=? AND identity_id=? AND kind='face'",
                (self.project_id, source),
            )
            connection.execute(
                "UPDATE identities SET updated_at=? WHERE project_id=? AND identity_id=?",
                (_now(), self.project_id, target),
            )
            connection.commit()

    @staticmethod
    def _merge_target(left: dict[str, Any], right: dict[str, Any]) -> tuple[str, str]:
        left_id = str(left["identity_id"])
        right_id = str(right["identity_id"])
        if left.get("confirmed") and not right.get("confirmed"):
            return left_id, right_id
        if right.get("confirmed") and not left.get("confirmed"):
            return right_id, left_id
        left_size = len(left.get("vectors", []))
        right_size = len(right.get("vectors", []))
        if left_size != right_size:
            return (left_id, right_id) if left_size > right_size else (right_id, left_id)
        left_key = (str(left.get("created_at", "")), left_id)
        right_key = (str(right.get("created_at", "")), right_id)
        return (left_id, right_id) if left_key <= right_key else (right_id, left_id)

    def _consolidate_auto_face_clusters(self) -> int:
        """Merge only strong, non-contradictory face fragments.

        This is intentionally conservative. Two identities observed in the same
        camera of the same Take are treated as different people. Two separately
        human-confirmed identities are never merged. A fragment may be absorbed
        into a human-confirmed identity only at a stronger similarity threshold.
        """

        merged = 0
        base_threshold = max(0.58, min(0.82, float(self.face_threshold) + 0.13))
        for _ in range(48):
            clusters = self._face_cluster_snapshot()
            ids = sorted(clusters)
            best_pair: tuple[str, str] | None = None
            best_score = -1.0
            for left_index, left_id in enumerate(ids):
                left = clusters[left_id]
                for right_id in ids[left_index + 1 :]:
                    right = clusters[right_id]
                    if left.get("confirmed") and right.get("confirmed"):
                        continue
                    if self._same_camera_cooccurrence(left, right):
                        continue
                    score, nearest, centroid_score = _pair_similarity(left["vectors"], right["vectors"])
                    threshold = base_threshold + (0.07 if left.get("confirmed") or right.get("confirmed") else 0.0)
                    # Require both a strong prototype relation and broader
                    # cluster agreement. This prevents a single accidental face
                    # crop from joining two otherwise unrelated actors.
                    if nearest < threshold or score < threshold - 0.025:
                        continue
                    if centroid_score < threshold - 0.13 and min(len(left["vectors"]), len(right["vectors"])) >= 2:
                        continue
                    if score > best_score:
                        best_score = score
                        best_pair = (left_id, right_id)
            if best_pair is None:
                break
            left = clusters[best_pair[0]]
            right = clusters[best_pair[1]]
            target, source = self._merge_target(left, right)
            self._merge_face_cluster(target, source)
            merged += 1
        return merged

    def _snapshot_human_confirmed(self, kind: str) -> list[dict[str, Any]]:
        with self.database.connection() as connection:
            identities = connection.execute(
                """
                SELECT identity_id, label, role_name, metadata_json, created_at
                FROM identities
                WHERE project_id=? AND kind=?
                  AND COALESCE(json_extract(metadata_json, '$.human_confirmed'), 0)=1
                """,
                (self.project_id, kind),
            ).fetchall()
            if not identities:
                return []
            obs_rows = connection.execute(
                """
                SELECT identity_id, group_id, clip_id, start, end, embedding, metadata_json
                FROM identity_observations
                WHERE project_id=? AND kind=? AND identity_id IS NOT NULL
                """,
                (self.project_id, kind),
            ).fetchall()
        footprints: dict[str, set[tuple[str, ...]]] = {}
        coarse_footprints: dict[str, set[tuple[str, str]]] = {}
        spatial_obs: dict[str, list[tuple[str, str, float, float, list[float]]]] = {}
        vecs_by_id: dict[str, list[list[float]]] = {}
        models_by_id: dict[str, dict[str, int]] = {}
        for obs in obs_rows:
            iid = str(obs["identity_id"] or "")
            meta = _json_object(obs["metadata_json"])
            gid = str(obs["group_id"] or "")
            if not iid or not gid:
                continue
            if kind == "face":
                cam = str(meta.get("camera", "") or "?")
                footprints.setdefault(iid, set()).add((gid, cam))
                bb = meta.get("bbox")
                if isinstance(bb, list) and len(bb) >= 4:
                    try:
                        bbox_f = [float(v) for v in bb[:4]]
                        spatial_obs.setdefault(iid, []).append(
                            (gid, cam, float(obs["start"] or 0.0), float(obs["end"] or 0.0), bbox_f)
                        )
                    except (TypeError, ValueError):
                        pass
                vec = _normalize(_decode_embedding(obs["embedding"]))
                if vec:
                    vecs_by_id.setdefault(iid, []).append(vec)
                mname = str(meta.get("model", "") or "").strip()
                if mname:
                    mc = models_by_id.setdefault(iid, {})
                    mc[mname] = mc.get(mname, 0) + 1
            else:
                cid = str(obs["clip_id"] or "")
                st = str(round(float(obs["start"] or 0.0), 1))
                footprints.setdefault(iid, set()).add((gid, cid, st))
                coarse_footprints.setdefault(iid, set()).add((gid, cid))
        result = []
        for row in identities:
            iid = str(row["identity_id"])
            vecs = vecs_by_id.get(iid, [])
            cent: list[float] = []
            if vecs:
                w = len(vecs[0])
                same = [v for v in vecs if len(v) == w]
                if same:
                    cent = _centroid(same)
            mc = models_by_id.get(iid, {})
            dom_model = max(mc, key=lambda k: mc[k]) if mc else ""
            result.append(
                {
                    "identity_id": iid,
                    "label": str(row["label"] or ""),
                    "role_name": str(row["role_name"] or ""),
                    "metadata": _json_object(row["metadata_json"]),
                    "created_at": str(row["created_at"] or ""),
                    "footprints": footprints.get(iid, set()),
                    "coarse_footprints": coarse_footprints.get(iid, set()),
                    "spatial_obs": spatial_obs.get(iid, []),
                    "centroid": cent,
                    "model": dom_model,
                }
            )
        return result

    def _snapshot_human_confirmed_faces(self) -> list[dict[str, Any]]:
        return self._snapshot_human_confirmed("face")

    def _rebuild_face_clusters_global(self, human_snapshots: list[dict[str, Any]] | None = None) -> int:
        """Run two-stage global constrained clustering over all latest-dim face tracks."""
        from .face_video_engine import cluster_face_tracks

        with self.database.connection() as connection:
            obs_rows = connection.execute(
                """
                SELECT observation_id, group_id, clip_id, start, end, confidence,
                       identity_id, embedding, metadata_json
                FROM identity_observations
                WHERE project_id=? AND kind='face' AND embedding IS NOT NULL
                """,
                (self.project_id,),
            ).fetchall()
        if not obs_rows:
            return 0

        parsed: list[dict[str, Any]] = []
        for row in obs_rows:
            vec = _normalize(_decode_embedding(row["embedding"]))
            if not vec:
                continue
            parsed.append(
                {
                    "observation_id": str(row["observation_id"]),
                    "group_id": str(row["group_id"] or ""),
                    "clip_id": str(row["clip_id"] or ""),
                    "start": float(row["start"] or 0),
                    "end": float(row["end"] or 0),
                    "confidence": float(row["confidence"] or 0),
                    "identity_id": str(row["identity_id"] or ""),
                    "embedding": vec,
                    "metadata": _json_object(row["metadata_json"]),
                }
            )
        if not parsed:
            return 0

        max_dim = max(len(item["embedding"]) for item in parsed)
        stale_ids = [item["observation_id"] for item in parsed if len(item["embedding"]) != max_dim]
        active = [item for item in parsed if len(item["embedding"]) == max_dim]
        if not active:
            return 0

        # Re-cluster globally over the current active embeddings without passing stale DB
        # identity_ids as hard Cannot-Merge anchors (which can keep split clusters of the same
        # actor apart or propagate previously mis-assigned labels).
        result = cluster_face_tracks(
            active,
            confirmed_anchors=None,
            core_threshold=self.face_threshold,
            attach_threshold=max(0.30, self.face_threshold - 0.02),
            min_core_takes=2,
        )
        clusters = result["clusters"]
        dropped_obs_ids = [active[i]["observation_id"] for i in result["dropped_indices"]]

        # Refresh Cast Album embeddings FIRST so role portraits live in the exact same vector
        # space as `active` before we match clusters back to human-confirmed identities.
        try:
            from .cast_album import CastAlbumStore, active_face_embedding_model

            CastAlbumStore(self.database, self.project_id, self.config.output_dir).reembed_stale_photos(
                target_dim=max_dim,
                target_model=active_face_embedding_model(),
            )
        except Exception:
            pass

        # Load Cast Album reference vectors keyed by role_name (only matching max_dim)
        album_vecs_by_role: dict[str, list[list[float]]] = {}
        try:
            with self.database.connection() as connection:
                arows = connection.execute(
                    """
                    SELECT r.role_name, p.embedding
                    FROM cast_album_photos AS p
                    JOIN cast_album_roles AS r
                      ON r.project_id=p.project_id AND r.role_id=p.role_id
                    WHERE p.project_id=? AND p.embedding IS NOT NULL
                    """,
                    (self.project_id,),
                ).fetchall()
            for arow in arows:
                rname = str(arow["role_name"] or "").strip()
                avec = _normalize(_decode_embedding(arow["embedding"]))
                if rname and len(avec) == max_dim:
                    album_vecs_by_role.setdefault(rname, []).append(avec)
        except Exception:
            album_vecs_by_role = {}

        # Determine dominant model name in `active` so we never compare embeddings across models
        active_models: dict[str, int] = {}
        for item in active:
            m = str(item["metadata"].get("model", "") or "").strip()
            if m:
                active_models[m] = active_models.get(m, 0) + 1
        active_model = max(active_models, key=lambda k: active_models[k]) if active_models else ""

        snapshots = list(human_snapshots or [])
        from .face_video_engine import _bbox_iou

        # Global best-first one-to-one matching of clusters <-> human-confirmed snapshots.
        # NEVER match purely on bare (group_id, camera) overlap: co-occurring actors in the
        # same two-shot would steal each other's role names!
        pair_candidates: list[tuple[int, float, int, int]] = []
        for c_idx, cluster in enumerate(clusters):
            idxs = cluster["track_indices"]
            if not idxs:
                continue
            c_cent = _normalize(cluster.get("centroid") or [])
            c_spatial_by_gc: dict[tuple[str, str], list[tuple[float, float, list[float]]]] = {}
            for i in idxs:
                meta_i = active[i]["metadata"]
                bb = meta_i.get("bbox")
                if isinstance(bb, list) and len(bb) >= 4:
                    try:
                        c_spatial_by_gc.setdefault(
                            (active[i]["group_id"], str(meta_i.get("camera", "") or "?")),
                            [],
                        ).append((active[i]["start"], active[i]["end"], [float(v) for v in bb[:4]]))
                    except (TypeError, ValueError):
                        pass

            for s_idx, snap in enumerate(snapshots):
                role_name = str(snap.get("role_name", "") or "").strip()
                album_refs = album_vecs_by_role.get(role_name) if role_name else None
                snap_cent = snap.get("centroid") or []
                snap_model = str(snap.get("model", "") or "").strip()

                # Priority 1: Cast Album visual truth for this role (when available in matching dim)
                if album_refs and c_cent and len(c_cent) == max_dim:
                    # Use median/trimmed support when a role has multiple photos to avoid one stray photo hijacking
                    sims = sorted((_cosine(c_cent, av) for av in album_refs), reverse=True)
                    best_sim = sims[0]
                    # If multiple album photos exist and top photo disagrees sharply with the rest, check consensus
                    if len(sims) >= 3 and sims[0] >= 0.45 and sims[1] < 0.20:
                        # Single outlier photo in a multi-photo album; require very high match or fallback to centroid
                        eff_sim = 0.5 * (sims[0] + sims[1])
                    else:
                        eff_sim = best_sim
                    if eff_sim >= 0.45:
                        pair_candidates.append((2, eff_sim, c_idx, s_idx))
                    continue

                # Priority 2: Same-model embedding centroid similarity
                if (
                    c_cent
                    and snap_cent
                    and len(snap_cent) == len(c_cent)
                    and (not active_model or not snap_model or snap_model == active_model)
                ):
                    emb_sim = _cosine(c_cent, snap_cent)
                    if emb_sim >= 0.45:
                        pair_candidates.append((1, emb_sim, c_idx, s_idx))
                    continue

                # Priority 3: Spatial bbox-IoU match across model upgrades (same Take + camera + bbox IoU >= 0.35)
                snap_spatial = snap.get("spatial_obs") or []
                if snap_spatial and c_spatial_by_gc:
                    matched_hits = 0
                    for sgid, scam, sstart, send, sbb in snap_spatial:
                        c_list = c_spatial_by_gc.get((sgid, scam))
                        if not c_list:
                            continue
                        for cstart, cend, cbb in c_list:
                            time_close = (min(send, cend) - max(sstart, cstart) >= -1.5)
                            if time_close and _bbox_iou(sbb, cbb) >= 0.35:
                                matched_hits += 1
                                break
                    min_needed = 1 if min(len(idxs), len(snap_spatial)) <= 2 else 2
                    if matched_hits >= min_needed:
                        pair_candidates.append((0, float(matched_hits), c_idx, s_idx))
                elif not snap_spatial and snap.get("footprints"):
                    # Synthetic tests without bbox metadata: preserve legacy footprint match only when no spatial/embedding info exists
                    cluster_fps = {
                        (active[i]["group_id"], str(active[i]["metadata"].get("camera", "") or "?"))
                        for i in idxs
                    }
                    overlap = len(cluster_fps & snap["footprints"])
                    if overlap > 0:
                        pair_candidates.append((0, float(overlap), c_idx, s_idx))

        pair_candidates.sort(key=lambda item: (-item[0], -item[1], item[2], item[3]))
        cluster_to_snap: dict[int, dict[str, Any]] = {}
        used_human_ids: set[str] = set()
        for _prio, _score, c_idx, s_idx in pair_candidates:
            if c_idx in cluster_to_snap:
                continue
            sid = str(snapshots[s_idx]["identity_id"])
            if sid in used_human_ids:
                continue
            cluster_to_snap[c_idx] = snapshots[s_idx]
            used_human_ids.add(sid)

        now = _now()
        updates: list[tuple[str, str]] = []
        created_counter = 0

        with self.database.connection() as connection:
            existing_ids = {
                str(r["identity_id"])
                for r in connection.execute(
                    "SELECT identity_id FROM identities WHERE project_id=? AND kind='face'",
                    (self.project_id,),
                ).fetchall()
            }
            next_num = self._next_candidate_number("face", connection=connection)
            all_human_ids = {str(s["identity_id"]) for s in snapshots if s.get("identity_id")}
            for c_idx, cluster in enumerate(clusters):
                idxs = cluster["track_indices"]
                if not idxs:
                    continue
                matched_snap = cluster_to_snap.get(c_idx)
                chosen_id = str(matched_snap["identity_id"]) if matched_snap else ""
                if not chosen_id:
                    # Reuse dominant existing unconfirmed identity_id in this cluster (never steal a human-confirmed ID!)
                    counts: dict[str, int] = {}
                    for i in idxs:
                        oid = active[i]["identity_id"]
                        if oid and oid not in used_human_ids and oid not in all_human_ids:
                            counts[oid] = counts.get(oid, 0) + 1
                    if counts:
                        chosen_id = max(counts, key=lambda k: counts[k])
                        used_human_ids.add(chosen_id)
                    else:
                        digest = hashlib.sha1(_encode_embedding(cluster["centroid"])).hexdigest()[:18]
                        chosen_id = f"face_{digest}"
                        if chosen_id in all_human_ids or chosen_id in used_human_ids:
                            chosen_id = f"face_{digest}_{c_idx}"
                        if chosen_id not in existing_ids:
                            label = f"人物候选 {next_num:02d}"
                            next_num += 1
                            connection.execute(
                                """
                                INSERT OR IGNORE INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at)
                                VALUES (?, ?, 'face', ?, '', ?, ?, ?)
                                """,
                                (
                                    chosen_id,
                                    self.project_id,
                                    label,
                                    json.dumps({"auto_cluster": True, "matching": "adaface-global"}),
                                    now,
                                    now,
                                ),
                            )
                            existing_ids.add(chosen_id)
                        used_human_ids.add(chosen_id)

                for i in idxs:
                    if active[i]["identity_id"] != chosen_id:
                        updates.append((chosen_id, active[i]["observation_id"]))

            # Restore any human-confirmed identity metadata if it was matched,
            # clearing stale cover_crop_path if it is missing or not in active face-v5 crops.
            active_crops_by_id: dict[str, set[str]] = {}
            for i in range(len(active)):
                cid = active[i]["identity_id"]
                crop_p = str(active[i]["metadata"].get("face_crop_path", "") or "").strip()
                if cid and crop_p:
                    active_crops_by_id.setdefault(cid, set()).add(crop_p)
            for cid, oid in updates:
                # updates maps (chosen_id, observation_id); also include chosen_id crops
                pass
            obs_crop_by_oid = {
                active[i]["observation_id"]: str(active[i]["metadata"].get("face_crop_path", "") or "").strip()
                for i in range(len(active))
            }
            for cid, oid in updates:
                crop_p = obs_crop_by_oid.get(oid, "")
                if crop_p:
                    active_crops_by_id.setdefault(cid, set()).add(crop_p)

            for snap in snapshots:
                if snap["identity_id"] in used_human_ids:
                    snap_meta = dict(snap["metadata"])
                    cover = str(snap_meta.get("cover_crop_path", "") or "").strip()
                    if cover:
                        valid_crops = active_crops_by_id.get(snap["identity_id"], set())
                        if not Path(cover).is_file() or (valid_crops and cover not in valid_crops):
                            snap_meta.pop("cover_crop_path", None)
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at)
                        VALUES (?, ?, 'face', ?, ?, ?, ?, ?)
                        """,
                        (
                            snap["identity_id"],
                            self.project_id,
                            snap["label"],
                            snap["role_name"],
                            json.dumps(snap_meta, ensure_ascii=False),
                            snap["created_at"] or now,
                            now,
                        ),
                    )
                    connection.execute(
                        "UPDATE identities SET metadata_json=?, updated_at=? WHERE project_id=? AND identity_id=?",
                        (json.dumps(snap_meta, ensure_ascii=False), now, self.project_id, snap["identity_id"]),
                    )

            if stale_ids or dropped_obs_ids:
                to_del = stale_ids + dropped_obs_ids
                for chunk_start in range(0, len(to_del), 400):
                    chunk = to_del[chunk_start : chunk_start + 400]
                    ph = ",".join("?" for _ in chunk)
                    connection.execute(
                        f"DELETE FROM identity_observations WHERE project_id=? AND observation_id IN ({ph})",
                        (self.project_id, *chunk),
                    )
            if updates:
                connection.executemany(
                    "UPDATE identity_observations SET identity_id=? WHERE project_id=? AND observation_id=?",
                    [(cid, self.project_id, oid) for cid, oid in updates],
                )
            # Clean up empty auto-clustered identities
            connection.execute(
                """
                DELETE FROM identities
                WHERE project_id=? AND kind='face'
                  AND COALESCE(json_extract(metadata_json, '$.human_confirmed'), 0)=0
                  AND identity_id NOT IN (
                    SELECT DISTINCT identity_id FROM identity_observations
                    WHERE project_id=? AND kind='face' AND identity_id IS NOT NULL
                  )
                """,
                (self.project_id, self.project_id),
            )
            self._deduplicate_auto_labels("face", connection)
            connection.commit()
        return len(updates) + len(dropped_obs_ids)

    def _rebuild_speaker_clusters_global(self, human_snapshots: list[dict[str, Any]] | None = None) -> int:
        """Run two-stage global constrained clustering over all latest-dim speaker turns."""
        from .speaker_cluster_engine import cluster_speaker_turns

        with self.database.connection() as connection:
            obs_rows = connection.execute(
                """
                SELECT observation_id, group_id, clip_id, start, end, confidence,
                       identity_id, embedding, metadata_json
                FROM identity_observations
                WHERE project_id=? AND kind='speaker' AND embedding IS NOT NULL
                """,
                (self.project_id,),
            ).fetchall()
        if not obs_rows:
            return 0

        parsed: list[dict[str, Any]] = []
        for row in obs_rows:
            vec = _normalize(_decode_embedding(row["embedding"]))
            if not vec:
                continue
            parsed.append(
                {
                    "observation_id": str(row["observation_id"]),
                    "group_id": str(row["group_id"] or ""),
                    "clip_id": str(row["clip_id"] or ""),
                    "start": float(row["start"] or 0),
                    "end": float(row["end"] or 0),
                    "confidence": float(row["confidence"] or 0),
                    "identity_id": str(row["identity_id"] or ""),
                    "embedding": vec,
                    "metadata": _json_object(row["metadata_json"]),
                }
            )
        if not parsed:
            return 0

        max_dim = max(len(item["embedding"]) for item in parsed)
        stale_ids = [item["observation_id"] for item in parsed if len(item["embedding"]) != max_dim]
        active = [item for item in parsed if len(item["embedding"]) == max_dim]
        if not active:
            return 0

        result = cluster_speaker_turns(
            active,
            core_threshold=self.speaker_threshold,
            attach_threshold=max(0.50, self.speaker_threshold - 0.06),
            min_core_duration=1.2,
        )
        clusters = result["clusters"]
        dropped_obs_ids = [active[i]["observation_id"] for i in result["dropped_indices"]]

        snapshots = list(human_snapshots or [])
        used_human_ids: set[str] = set()
        now = _now()
        updates: list[tuple[str, str]] = []
        created_counter = 0

        with self.database.connection() as connection:
            existing_ids = {
                str(r["identity_id"])
                for r in connection.execute(
                    "SELECT identity_id FROM identities WHERE project_id=? AND kind='speaker'",
                    (self.project_id,),
                ).fetchall()
            }
            for cluster in clusters:
                idxs = cluster["track_indices"]
                if not idxs:
                    continue
                cluster_fps = {
                    (active[i]["group_id"], active[i]["clip_id"], str(round(float(active[i]["start"] or 0.0), 1)))
                    for i in idxs
                }
                cluster_coarse = {(active[i]["group_id"], active[i]["clip_id"]) for i in idxs}
                chosen_id = ""
                best_score = (0, 0)
                for snap in snapshots:
                    sid = snap["identity_id"]
                    if sid in used_human_ids:
                        continue
                    exact_overlap = len(cluster_fps & snap["footprints"])
                    coarse_overlap = len(cluster_coarse & snap.get("coarse_footprints", set()))
                    score = (exact_overlap, coarse_overlap)
                    if score > best_score:
                        best_score = score
                        chosen_id = sid
                if chosen_id:
                    used_human_ids.add(chosen_id)
                else:
                    counts: dict[str, int] = {}
                    for i in idxs:
                        oid = active[i]["identity_id"]
                        if oid and oid not in used_human_ids:
                            counts[oid] = counts.get(oid, 0) + 1
                    if counts:
                        chosen_id = max(counts, key=lambda k: counts[k])
                        used_human_ids.add(chosen_id)
                    else:
                        digest = hashlib.sha1(_encode_embedding(cluster["centroid"])).hexdigest()[:18]
                        chosen_id = f"speaker_{digest}"
                        if chosen_id not in existing_ids:
                            created_counter += 1
                            connection.execute(
                                """
                                INSERT OR IGNORE INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at)
                                VALUES (?, ?, 'speaker', ?, '', ?, ?, ?)
                                """,
                                (
                                    chosen_id,
                                    self.project_id,
                                    f"声音候选 {len(existing_ids) + created_counter:02d}",
                                    json.dumps({"auto_cluster": True, "matching": "wespeaker-global"}),
                                    now,
                                    now,
                                ),
                            )
                            existing_ids.add(chosen_id)
                        used_human_ids.add(chosen_id)

                for i in idxs:
                    if active[i]["identity_id"] != chosen_id:
                        updates.append((chosen_id, active[i]["observation_id"]))

            for snap in snapshots:
                if snap["identity_id"] in used_human_ids:
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at)
                        VALUES (?, ?, 'speaker', ?, ?, ?, ?, ?)
                        """,
                        (
                            snap["identity_id"],
                            self.project_id,
                            snap["label"],
                            snap["role_name"],
                            json.dumps(snap["metadata"], ensure_ascii=False),
                            snap["created_at"] or now,
                            now,
                        ),
                    )

            if stale_ids or dropped_obs_ids:
                to_del = stale_ids + dropped_obs_ids
                for chunk_start in range(0, len(to_del), 400):
                    chunk = to_del[chunk_start : chunk_start + 400]
                    ph = ",".join("?" for _ in chunk)
                    connection.execute(
                        f"DELETE FROM identity_observations WHERE project_id=? AND observation_id IN ({ph})",
                        (self.project_id, *chunk),
                    )
            if updates:
                connection.executemany(
                    "UPDATE identity_observations SET identity_id=? WHERE project_id=? AND observation_id=?",
                    [(cid, self.project_id, oid) for cid, oid in updates],
                )
            connection.execute(
                """
                DELETE FROM identities
                WHERE project_id=? AND kind='speaker'
                  AND COALESCE(json_extract(metadata_json, '$.human_confirmed'), 0)=0
                  AND identity_id NOT IN (
                    SELECT DISTINCT identity_id FROM identity_observations
                    WHERE project_id=? AND kind='speaker' AND identity_id IS NOT NULL
                  )
                """,
                (self.project_id, self.project_id),
            )
            connection.commit()
        return len(updates) + len(dropped_obs_ids)

    def _sweep_project_face_cache(self) -> dict[str, int]:
        """Prune raw sampled frames for confident/resolved identities and orphaned crops no longer in DB."""
        root = self.identity_frame_root
        if not root.is_dir() or root.is_symlink():
            return {"pruned_files": 0, "pruned_bytes": 0}
        try:
            root_resolved = root.resolve()
        except OSError:
            return {"pruned_files": 0, "pruned_bytes": 0}

        active_crops: set[Path] = set()
        identity_takes: dict[str, set[str]] = {}
        confirmed_identities: set[str] = set()
        obs_records: list[tuple[str, str, dict[str, Any]]] = []

        with self.database.connection() as connection:
            id_rows = connection.execute(
                "SELECT identity_id, metadata_json FROM identities WHERE project_id=? AND kind='face'",
                (self.project_id,),
            ).fetchall()
            for row in id_rows:
                iid = str(row["identity_id"] or "")
                meta = _json_object(row["metadata_json"])
                if meta.get("human_confirmed"):
                    confirmed_identities.add(iid)
                cover = str(meta.get("cover_crop_path", "") or "").strip()
                if cover:
                    try:
                        active_crops.add(Path(cover).resolve())
                    except OSError:
                        pass
            obs_rows = connection.execute(
                "SELECT identity_id, group_id, metadata_json FROM identity_observations WHERE project_id=? AND kind='face'",
                (self.project_id,),
            ).fetchall()
            for row in obs_rows:
                iid = str(row["identity_id"] or "")
                gid = str(row["group_id"] or "")
                meta = _json_object(row["metadata_json"])
                obs_records.append((iid, gid, meta))
                if iid and gid:
                    identity_takes.setdefault(iid, set()).add(gid)
                crop = str(meta.get("face_crop_path", "") or "").strip()
                if crop:
                    try:
                        active_crops.add(Path(crop).resolve())
                    except OSError:
                        pass

        # Identities that are human-confirmed or reliably matched across >=2 Takes no longer need raw full frames
        resolved_identities = set(confirmed_identities) | {
            iid for iid, takes in identity_takes.items() if len(takes) >= 2
        }
        keep_raw_frames: set[Path] = set()
        for iid, _gid, meta in obs_records:
            if iid in resolved_identities:
                continue
            if meta.get("track_confident") is True:
                continue
            src = str(meta.get("source_frame_path", meta.get("frame_path", "")) or "").strip()
            if src:
                try:
                    keep_raw_frames.add(Path(src).resolve())
                except OSError:
                    pass

        pruned_files = 0
        pruned_bytes = 0
        for dirpath, _dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
            current = Path(dirpath)
            is_crop_dir = current.name in {"faces", "existing-faces"}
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
                    if is_crop_dir:
                        if resolved in active_crops:
                            continue
                    else:
                        if resolved in keep_raw_frames:
                            continue
                    size = candidate.stat().st_size
                    candidate.unlink(missing_ok=True)
                    pruned_files += 1
                    pruned_bytes += size
                except OSError:
                    continue
            if current != root:
                try:
                    if not any(current.iterdir()):
                        current.rmdir()
                except OSError:
                    pass
        return {"pruned_files": pruned_files, "pruned_bytes": pruned_bytes}

    def run(
        self,
        kind: str,
        *,
        group_ids: list[str] | None = None,
        force_reindex: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        human_snapshots = self._snapshot_human_confirmed(kind) if kind in {"face", "speaker"} else []
        requested = list(dict.fromkeys(str(value) for value in (group_ids or []) if str(value)))
        if requested and not force_reindex:
            pending = [group_id for group_id in requested if not self._already_indexed(kind, group_id)]
            if not pending:
                if kind == "face":
                    merged = self._rebuild_face_clusters_global(human_snapshots)
                    cache_cleanup = self._sweep_project_face_cache()
                elif kind == "speaker":
                    merged = self._rebuild_speaker_clusters_global(human_snapshots)
                    cache_cleanup = {"pruned_files": 0, "pruned_bytes": 0}
                else:
                    merged = 0
                    cache_cleanup = {"pruned_files": 0, "pruned_bytes": 0}
                return {
                    "status": "completed",
                    "kind": kind,
                    "processed": 0,
                    "observations": 0,
                    "failed": 0,
                    "total": 0,
                    "skipped_cached": True,
                    "merged_clusters": merged,
                    "cache_cleanup": cache_cleanup,
                    "intelligence": self.database.project_intelligence(self.project_id),
                }
            requested = pending
        result = super().run(kind, group_ids=requested or None, **kwargs)
        if kind in {"face", "speaker"}:
            merged = (
                self._rebuild_face_clusters_global(human_snapshots)
                if kind == "face"
                else self._rebuild_speaker_clusters_global(human_snapshots)
            )
            result["merged_clusters"] = merged
            if kind == "face":
                try:
                    result["cache_cleanup"] = self._sweep_project_face_cache()
                except Exception:
                    pass
            if merged:
                try:
                    from .identity_rescue import apply_identity_rescue
                    apply_identity_rescue(self.config)
                except Exception:
                    pass
        return result


__all__ = ["FaceEmbeddingProvider", "SpeakerEmbeddingProvider", "IdentityIndexer"]