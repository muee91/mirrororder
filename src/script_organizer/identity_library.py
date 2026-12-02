from __future__ import annotations

from collections import defaultdict

from .identity_index import _cosine, _decode_embedding, _normalize

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any, Sequence

from .face_quality import (
    cached_crop_metrics,
    cached_frame_eye_metrics,
    face_observation_rank,
    identity_quality_flags,
)
from .workspace_db import WorkspaceDatabase


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json_object(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    try:
        decoded = json.loads(str(value or "{}"))
    except ValueError:
        return {}
    return dict(decoded) if isinstance(decoded, dict) else {}


class IdentityLibrary:
    """App-only management layer over device-local actor/speaker identities.

    Embedding blobs never leave the workspace database through this API. Human
    labels and role names are durable local metadata and are preserved across
    automatic re-indexing.
    """

    _guard_lock = RLock()
    _guarded_databases: set[tuple[Path, int]] = set()

    def __init__(self, database: WorkspaceDatabase, project_id: str, *, install_guard: bool = True):
        self.database = database
        self.project_id = str(project_id or "").strip()
        if not self.project_id:
            raise ValueError("project_id 不能为空")
        if install_guard:
            self._install_confirmation_guard()

    def _install_confirmation_guard(self) -> None:
        """Prevent automatic cluster upserts from clobbering human labels."""
        database_path = self.database.path.resolve()
        database_key = (database_path, database_path.stat().st_ino)
        with self._guard_lock:
            if database_key in self._guarded_databases:
                return
            with self.database.connection() as connection:
                connection.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS protect_human_identity_labels
                    BEFORE UPDATE OF label, role_name, metadata_json ON identities
                    WHEN COALESCE(json_extract(OLD.metadata_json, '$.human_confirmed'), 0) = 1
                     AND COALESCE(json_extract(NEW.metadata_json, '$.auto_cluster'), 0) = 1
                    BEGIN
                        SELECT RAISE(IGNORE);
                    END
                    """
                )
                connection.commit()
            self._guarded_databases.add(database_key)

    def _refresh_mapping_rescue(self) -> None:
        """Re-evaluate derived local mapping evidence after human role edits.

        This is intentionally best-effort. Editing the local actor/voice library
        must never fail because project outputs are missing or the local
        intelligence layer is damaged.
        """
        try:
            with self.database.connection() as connection:
                row = connection.execute(
                    "SELECT config_path FROM projects WHERE project_id=? LIMIT 1",
                    (self.project_id,),
                ).fetchone()
            if row is None:
                return
            config_path = Path(str(row[0] or "")).expanduser()
            if not config_path.is_file():
                return
            from .config import ProjectConfig
            from .identity_rescue import apply_identity_rescue

            apply_identity_rescue(ProjectConfig.from_file(config_path))
        except Exception:
            return

    def list(self, kind: str = "") -> list[dict[str, Any]]:
        if kind and kind not in {"face", "speaker"}:
            raise ValueError("identity kind 必须是 face 或 speaker")
        clause = "AND i.kind=?" if kind else ""
        parameters: tuple[Any, ...] = (self.project_id, kind) if kind else (self.project_id,)
        with self.database.connection() as connection:
            rows = connection.execute(
                f"""
                SELECT i.identity_id, i.kind, i.label, i.role_name, i.metadata_json,
                       i.created_at, i.updated_at,
                       COUNT(o.observation_id) AS observation_count,
                       AVG(o.confidence) AS average_confidence,
                       COUNT(DISTINCT o.group_id) AS take_count,
                       MIN(o.group_id) AS example_group_id
                FROM identities AS i
                LEFT JOIN identity_observations AS o
                  ON o.project_id=i.project_id AND o.identity_id=i.identity_id
                WHERE i.project_id=? {clause}
                GROUP BY i.identity_id
                ORDER BY i.kind, observation_count DESC, i.created_at, i.identity_id
                """,
                parameters,
            ).fetchall()

        identity_ids = [str(row["identity_id"] or "") for row in rows]
        observations_by_identity: dict[str, list[sqlite3.Row]] = {
            identity_id: [] for identity_id in identity_ids if identity_id
        }
        if observations_by_identity:
            placeholders = ",".join("?" for _ in observations_by_identity)
            with self.database.connection() as connection:
                observations = connection.execute(
                    f"""
                    SELECT identity_id, group_id, clip_id, start, end, confidence,
                           observation_id, metadata_json
                    FROM identity_observations
                    WHERE project_id=? AND identity_id IN ({placeholders})
                    """,
                    (self.project_id, *observations_by_identity),
                ).fetchall()
            for observation in observations:
                identity_id = str(observation["identity_id"] or "")
                if identity_id in observations_by_identity:
                    observations_by_identity[identity_id].append(observation)

        result = []
        for row in rows:
            metadata = _json_object(row["metadata_json"])
            identity_id = str(row["identity_id"] or "")
            obs_count = int(row["observation_count"] or 0)
            confirmed = bool(metadata.get("human_confirmed"))
            if obs_count == 0 and not confirmed and bool(metadata.get("auto_cluster")):
                continue
            observations = observations_by_identity.get(identity_id, [])
            cover_crop_path = str(metadata.get("cover_crop_path", "") or "").strip()
            example = self._example_from_observations(observations, cover_crop_path=cover_crop_path)
            occurrences = self._occurrences_from_observations(observations)
            result.append(
                {
                    "identity_id": identity_id,
                    "kind": str(row["kind"]),
                    "label": str(row["label"] or ""),
                    "role_name": str(row["role_name"] or ""),
                    "observation_count": obs_count,
                    "take_count": int(row["take_count"] or 0),
                    "average_confidence": float(row["average_confidence"] or 0),
                    "example_group_id": str(row["example_group_id"] or ""),
                    "confirmed": confirmed,
                    "disposition": str(metadata.get("disposition", "active") or "active"),
                    "created_at": str(row["created_at"] or ""),
                    "updated_at": str(row["updated_at"] or ""),
                    "example": example or None,
                    "occurrences": occurrences,
                }
            )
        return result

    @staticmethod
    def _occurrences_from_observations(observations: Sequence[sqlite3.Row]) -> list[dict[str, Any]]:
        ordered = sorted(
            observations,
            key=lambda row: (
                -float(row["confidence"] or 0),
                str(row["group_id"] or ""),
                float(row["start"] or 0),
                str(row["observation_id"] or ""),
            ),
        )
        result: list[dict[str, Any]] = []
        seen_groups: set[str] = set()
        for row in ordered:
            group_id = str(row["group_id"] or "")
            if not group_id or group_id in seen_groups:
                continue
            seen_groups.add(group_id)
            metadata = _json_object(row["metadata_json"])
            result.append(
                {
                    "group_id": group_id,
                    "clip_id": str(row["clip_id"] or ""),
                    "camera": str(metadata.get("camera", "") or ""),
                    "start": float(row["start"] or 0),
                    "end": float(row["end"] or 0),
                    "source_time": float(metadata.get("source_time", row["start"]) or 0),
                    "confidence": float(row["confidence"] or 0),
                    "transcript_text": str(metadata.get("text", "") or "")[:180],
                }
            )
            if len(result) >= 12:
                break
        return result

    def _occurrences(self, identity_id: str, limit: int = 12) -> list[dict[str, Any]]:
        """Return clustered Take evidence that can be opened in the workbench."""

        with self.database.connection() as connection:
            rows = connection.execute(
                """
                SELECT o.group_id, o.clip_id, o.start, o.end, o.confidence,
                       o.metadata_json
                FROM identity_observations AS o
                WHERE o.project_id=? AND o.identity_id=?
                ORDER BY o.confidence DESC, o.group_id, o.start, o.observation_id
                LIMIT ?
                """,
                (self.project_id, identity_id, max(1, min(60, int(limit)))),
            ).fetchall()
        result: list[dict[str, Any]] = []
        seen_groups: set[str] = set()
        for row in rows:
            group_id = str(row["group_id"] or "")
            if not group_id or group_id in seen_groups:
                continue
            seen_groups.add(group_id)
            metadata = _json_object(row["metadata_json"])
            result.append(
                {
                    "group_id": group_id,
                    "clip_id": str(row["clip_id"] or ""),
                    "camera": str(metadata.get("camera", "") or ""),
                    "start": float(row["start"] or 0),
                    "end": float(row["end"] or 0),
                    "source_time": float(metadata.get("source_time", row["start"]) or 0),
                    "confidence": float(row["confidence"] or 0),
                    "transcript_text": str(metadata.get("text", "") or "")[:180],
                }
            )
        return result

    @staticmethod
    def _example_from_observations(
        observations: Sequence[sqlite3.Row],
        *,
        cover_crop_path: str = "",
    ) -> dict[str, Any]:
        if not observations:
            return {}
        parsed_meta: list[dict[str, Any]] = [_json_object(item["metadata_json"]) for item in observations]
        scored = sorted(
            zip(observations, parsed_meta),
            key=lambda pair: (
                face_observation_rank(
                    pair[1],
                    float(pair[0]["confidence"] or 0),
                    float(pair[0]["end"] or 0) - float(pair[0]["start"] or 0),
                    prefer_crop=True,
                ),
            ),
            reverse=True,
        )
        # Auto-measure top candidate crops & source-frame eye openness in-memory
        enriched_head: list[tuple[sqlite3.Row, dict[str, Any]]] = []
        for item, item_meta in scored[:6]:
            crop = str(item_meta.get("face_crop_path", "") or "").strip()
            updated = item_meta
            if crop and ("sharpness" not in updated or "is_monochrome" not in updated):
                metrics = cached_crop_metrics(crop)
                if metrics:
                    updated = {**updated, **metrics}
            if "eye_open_score" not in updated or "edge_clipped" not in updated:
                src_frame = str(updated.get("source_frame_path", updated.get("frame_path", "")) or "").strip()
                if src_frame:
                    frame_metrics = cached_frame_eye_metrics(src_frame, updated.get("bbox"), updated.get("landmarks"))
                    if frame_metrics:
                        updated = {**updated, **frame_metrics}
            enriched_head.append((item, updated))
        enriched_head.sort(
            key=lambda pair: face_observation_rank(
                pair[1],
                float(pair[0]["confidence"] or 0),
                float(pair[0]["end"] or 0) - float(pair[0]["start"] or 0),
                prefer_crop=True,
            ),
            reverse=True,
        )
        scored = enriched_head + scored[6:]
        row, metadata = scored[0]
        crop_paths: list[str] = []
        seen_crops: set[str] = set()
        if cover_crop_path:
            seen_crops.add(cover_crop_path)
            crop_paths.append(cover_crop_path)
        for _item, item_meta in scored:
            crop = str(item_meta.get("face_crop_path", "") or "").strip()
            if crop and crop not in seen_crops:
                seen_crops.add(crop)
                crop_paths.append(crop)
                if len(crop_paths) >= 6:
                    break
        quality = identity_quality_flags([item_meta for _item, item_meta in scored])
        return {
            "group_id": str(row["group_id"] or ""),
            "clip_id": str(row["clip_id"] or ""),
            "start": float(row["start"] or 0),
            "end": float(row["end"] or 0),
            "confidence": float(row["confidence"] or 0),
            # A person-labeling surface must never fall back to the complete
            # camera frame. The source frame remains traceable metadata only.
            "face_crop_path": cover_crop_path or str(metadata.get("face_crop_path", "") or ""),
            "face_crop_paths": crop_paths,
            "source_frame_path": str(
                metadata.get("source_frame_path", metadata.get("frame_path", "")) or ""
            ),
            "camera": str(metadata.get("camera", "") or ""),
            "source_time": float(metadata.get("source_time", row["start"]) or 0),
            "transcript_text": str(metadata.get("text", "") or "")[:600],
            **quality,
        }

    def _example(self, identity_id: str) -> dict[str, Any]:
        """Return one local, inspectable sample without exposing embeddings."""
        with self.database.connection() as connection:
            row = connection.execute(
                """
                SELECT o.group_id, o.clip_id, o.start, o.end, o.confidence,
                       o.metadata_json
                FROM identity_observations AS o
                WHERE o.project_id=? AND o.identity_id=?
                ORDER BY o.confidence DESC, (o.end-o.start) DESC, o.observation_id
                LIMIT 1
                """,
                (self.project_id, identity_id),
            ).fetchone()
        if row is None:
            return {}
        metadata = _json_object(row["metadata_json"])
        face_crop_path = str(metadata.get("face_crop_path", "") or "")
        return {
            "group_id": str(row["group_id"] or ""),
            "clip_id": str(row["clip_id"] or ""),
            "start": float(row["start"] or 0),
            "end": float(row["end"] or 0),
            "confidence": float(row["confidence"] or 0),
            # A person-labeling surface must never fall back to the complete
            # camera frame. The source frame remains traceable metadata only.
            "face_crop_path": face_crop_path,
            "source_frame_path": str(
                metadata.get("source_frame_path", metadata.get("frame_path", "")) or ""
            ),
            "camera": str(metadata.get("camera", "") or ""),
            "source_time": float(metadata.get("source_time", row["start"]) or 0),
            "transcript_text": str(metadata.get("text", "") or "")[:600],
        }

    def get(self, identity_id: str) -> dict[str, Any]:
        identity_id = str(identity_id or "")
        for row in self.list():
            if row["identity_id"] == identity_id:
                return row
        raise KeyError(identity_id)

    def update(
        self,
        identity_id: str,
        *,
        label: str,
        role_name: str,
        disposition: str | None = None,
        merge_same_role: bool = False,
        confirmed: bool | None = None,
    ) -> dict[str, Any]:
        identity_id = str(identity_id or "").strip()
        if not identity_id:
            raise ValueError("identity_id 不能为空")
        label = str(label or "").strip()[:120]
        role_name = str(role_name or "").strip()[:120]
        if disposition is not None and disposition not in {"active", "extra", "ignored"}:
            raise ValueError("disposition 必须是 active、extra 或 ignored")

        merge_target_id: str | None = None
        with self.database.connection() as connection:
            row = connection.execute(
                """
                SELECT kind, label, role_name, metadata_json FROM identities
                WHERE project_id=? AND identity_id=?
                """,
                (self.project_id, identity_id),
            ).fetchone()
            if row is None:
                raise KeyError(identity_id)
            kind = str(row["kind"] or "")
            metadata = _json_object(row["metadata_json"])
            unconfirm = confirmed is False
            next_disp = "active" if unconfirm else (disposition or str(metadata.get("disposition", "active") or "active"))
            if unconfirm:
                role_name = ""
            elif next_disp == "extra" and not role_name:
                role_name = "群演"

            if not unconfirm and merge_same_role and next_disp == "active" and role_name:
                existing_rows = connection.execute(
                    """
                    SELECT identity_id, label, role_name, metadata_json
                    FROM identities
                    WHERE project_id=? AND kind=? AND LOWER(role_name)=LOWER(?) AND identity_id!=?
                    ORDER BY created_at ASC, identity_id ASC
                    """,
                    (self.project_id, kind, role_name, identity_id),
                ).fetchall()
                target_row = next(
                    (
                        item
                        for item in existing_rows
                        if _json_object(item["metadata_json"]).get("disposition", "active") != "ignored"
                        and bool(_json_object(item["metadata_json"]).get("human_confirmed"))
                    ),
                    None,
                )
                if target_row is not None:
                    merge_target_id = str(target_row["identity_id"])

            if merge_target_id is None:
                metadata.pop("auto_cluster", None)
                metadata["human_confirmed"] = not unconfirm
                metadata["human_updated_at"] = _now()
                metadata["disposition"] = next_disp
                connection.execute(
                    """
                    UPDATE identities
                    SET label=?, role_name=?, metadata_json=?, updated_at=?
                    WHERE project_id=? AND identity_id=?
                    """,
                    (
                        label,
                        role_name,
                        json.dumps(metadata, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                        _now(),
                        self.project_id,
                        identity_id,
                    ),
                )
                connection.commit()
        if merge_target_id is not None:
            return self.merge(merge_target_id, [identity_id])
        result = self.get(identity_id)
        self._refresh_mapping_rescue()
        return result

    def set_cover_crop(self, identity_id: str, crop_path: str) -> dict[str, Any]:
        identity_id = str(identity_id or "").strip()
        if not identity_id:
            raise ValueError("identity_id 不能为空")
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT metadata_json FROM identities WHERE project_id=? AND identity_id=?",
                (self.project_id, identity_id),
            ).fetchone()
            if row is None:
                raise KeyError(identity_id)
            metadata = _json_object(row["metadata_json"])
            metadata["cover_crop_path"] = str(crop_path or "").strip()
            connection.execute(
                "UPDATE identities SET metadata_json=?, updated_at=? WHERE project_id=? AND identity_id=?",
                (json.dumps(metadata, ensure_ascii=False, separators=(",", ":"), sort_keys=True), _now(), self.project_id, identity_id),
            )
            connection.commit()
        return self.get(identity_id)

    def set_disposition_batch(
        self,
        identity_ids: Sequence[str],
        *,
        disposition: str,
        role_name: str = "",
        confirmed: bool | None = None,
    ) -> list[dict[str, Any]]:
        if disposition not in {"active", "extra", "ignored"}:
            raise ValueError("disposition 必须是 active、extra 或 ignored")
        clean_ids = [str(item or "").strip() for item in identity_ids if str(item or "").strip()]
        if not clean_ids:
            raise ValueError("identity_ids 不能为空")
        clean_role = str(role_name or "").strip()[:120]
        now = _now()
        updated_ids: list[str] = []
        with self.database.connection() as connection:
            for identity_id in clean_ids:
                row = connection.execute(
                    "SELECT role_name, metadata_json FROM identities WHERE project_id=? AND identity_id=?",
                    (self.project_id, identity_id),
                ).fetchone()
                if row is None:
                    continue
                metadata = _json_object(row["metadata_json"])
                existing_role = str(row["role_name"] or "").strip()
                unconfirm = confirmed is False or (
                    confirmed is None
                    and disposition == "active"
                    and not clean_role
                    and existing_role in {"", "群演"}
                )
                metadata.pop("auto_cluster", None)
                metadata["human_confirmed"] = not unconfirm
                metadata["human_updated_at"] = now
                metadata["disposition"] = "active" if unconfirm else disposition
                next_role = "" if unconfirm else (
                    clean_role or ("群演" if disposition == "extra" else existing_role)
                )
                connection.execute(
                    """
                    UPDATE identities
                    SET role_name=?, metadata_json=?, updated_at=?
                    WHERE project_id=? AND identity_id=?
                    """,
                    (
                        next_role,
                        json.dumps(metadata, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
                        now,
                        self.project_id,
                        identity_id,
                    ),
                )
                updated_ids.append(identity_id)
            connection.commit()
        self._refresh_mapping_rescue()
        all_rows = {row["identity_id"]: row for row in self.list()}
        return [all_rows[iid] for iid in updated_ids if iid in all_rows]

    def merge_suggestions(
        self,
        *,
        min_shared_groups: int = 2,
        min_containment: float = 0.6,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Same-kind identity pairs that likely describe the same person.

        聚类常把同一人拆成多个候选（跨场噪音/遮挡）。若两个同类型身份的
        出场 Take 集合高度重合（共享组数 ≥ min_shared_groups 且较小集合的
        包含率 ≥ min_containment），建议把较小的合并进较大的。纯读取，不
        改任何数据；合并由人工通过 merge() 执行。
        """
        with self.database.connection() as connection:
            observation_rows = connection.execute(
                """
                SELECT DISTINCT identity_id, group_id
                FROM identity_observations
                WHERE project_id=? AND identity_id != ''
                """,
                (self.project_id,),
            ).fetchall()
            identity_rows = connection.execute(
                "SELECT identity_id, kind, label, metadata_json FROM identities WHERE project_id=?",
                (self.project_id,),
            ).fetchall()
        groups_by_identity: dict[str, set[str]] = {}
        for row in observation_rows:
            groups_by_identity.setdefault(str(row["identity_id"] or ""), set()).add(str(row["group_id"] or ""))
        meta = {}
        for row in identity_rows:
            metadata = _json_object(row["metadata_json"])
            meta[str(row["identity_id"])] = {
                "kind": str(row["kind"] or ""),
                "label": str(row["label"] or ""),
                "confirmed": bool(metadata.get("human_confirmed")),
            }
        candidate_ids = [
            identity_id
            for identity_id, groups in groups_by_identity.items()
            if meta.get(identity_id, {}).get("kind") in {"face", "speaker"} and groups
        ]
        candidate_ids.sort(key=lambda identity_id: (-len(groups_by_identity[identity_id]), identity_id))

        suggestions: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for position, larger in enumerate(candidate_ids):
            larger_groups = groups_by_identity[larger]
            for smaller in candidate_ids[position + 1:]:
                if meta.get(larger, {}).get("kind") != meta.get(smaller, {}).get("kind"):
                    continue
                smaller_groups = groups_by_identity[smaller]
                shared = larger_groups & smaller_groups
                if len(shared) < min_shared_groups:
                    continue
                containment = len(shared) / max(1, min(len(larger_groups), len(smaller_groups)))
                if containment < min_containment:
                    continue
                pair_key = (min(larger, smaller), max(larger, smaller))
                seen_pairs.add(pair_key)
                suggestions.append(
                    {
                        "kind": meta[larger]["kind"],
                        "target_identity_id": larger,
                        "target_label": meta[larger]["label"],
                        "target_groups": len(larger_groups),
                        "source_identity_id": smaller,
                        "source_label": meta[smaller]["label"],
                        "source_groups": len(smaller_groups),
                        "shared_groups": len(shared),
                        "containment": round(containment, 3),
                    }
                )

        # Cross-Take visual similarity merge suggestions for active face clusters
        face_ids = [iid for iid in candidate_ids if meta.get(iid, {}).get("kind") == "face"]
        if len(face_ids) >= 2:
            with self.database.connection() as connection:
                face_obs = connection.execute(
                    """
                    SELECT o.identity_id, o.group_id, o.start, o.end, o.embedding, o.metadata_json,
                           i.role_name, i.metadata_json AS id_meta
                    FROM identity_observations AS o
                    JOIN identities AS i ON i.project_id=o.project_id AND i.identity_id=o.identity_id
                    WHERE o.project_id=? AND o.kind='face' AND o.embedding IS NOT NULL
                    """,
                    (self.project_id,),
                ).fetchall()
            try:
                import numpy as np  # type: ignore[import-not-found]
            except ImportError:
                np = None  # type: ignore[assignment]
            vecs_by_id: dict[str, list[Any]] = defaultdict(list)
            spans_by_id: dict[str, list[tuple[str, str, float, float]]] = defaultdict(list)
            role_by_id: dict[str, str] = {}
            disp_by_id: dict[str, str] = {}
            for frow in face_obs:
                iid = str(frow["identity_id"] or "")
                id_meta = _json_object(frow["id_meta"])
                disp = str(id_meta.get("disposition", "active") or "active")
                disp_by_id[iid] = disp
                if disp == "ignored":
                    continue
                role_by_id[iid] = str(frow["role_name"] or "").strip()
                if np is not None:
                    raw_b = bytes(frow["embedding"])
                    if raw_b and not (len(raw_b) & 3):
                        arr = np.frombuffer(raw_b, dtype="<f4")
                        nrm = float(np.linalg.norm(arr))
                        if nrm > 1e-12:
                            vecs_by_id[iid].append((arr / nrm).astype(np.float32, copy=False))
                else:
                    vec = _normalize(_decode_embedding(frow["embedding"]))
                    if vec:
                        vecs_by_id[iid].append(vec)
                ometa = _json_object(frow["metadata_json"])
                gid = str(frow["group_id"] or "")
                cam = str(ometa.get("camera", "") or "?")
                if gid:
                    spans_by_id[iid].append((gid, cam, float(frow["start"] or 0), float(frow["end"] or 0)))

            centroids: dict[str, list[float]] = {}
            for iid, vecs in vecs_by_id.items():
                if np is not None:
                    w = int(vecs[0].shape[0])
                    same = [v for v in vecs if int(v.shape[0]) == w]
                    if same:
                        cent_np = np.mean(np.stack(same, axis=0), axis=0)
                        nrm = float(np.linalg.norm(cent_np))
                        if nrm > 1e-12:
                            centroids[iid] = (cent_np / nrm).tolist()
                else:
                    w = len(vecs[0])
                    same = [v for v in vecs if len(v) == w]
                    if same:
                        cent = _normalize([sum(v[k] for v in same) / len(same) for k in range(w)])
                        if cent:
                            centroids[iid] = cent

            active_faces = [iid for iid in face_ids if iid in centroids and disp_by_id.get(iid) != "ignored"]
            for pos, larger in enumerate(active_faces):
                c_l = centroids[larger]
                for smaller in active_faces[pos + 1 :]:
                    pair_key = (min(larger, smaller), max(larger, smaller))
                    if pair_key in seen_pairs:
                        continue
                    c_s = centroids[smaller]
                    if len(c_l) != len(c_s):
                        continue
                    if (
                        meta.get(larger, {}).get("confirmed")
                        and meta.get(smaller, {}).get("confirmed")
                        and role_by_id.get(larger)
                        and role_by_id.get(smaller)
                        and role_by_id.get(larger) != role_by_id.get(smaller)
                    ):
                        continue
                    sim = _cosine(c_l, c_s)
                    thresh = 0.36 if len(c_l) >= 256 else 0.48
                    if sim < thresh:
                        continue
                    # Check same-(group, camera) time overlap >= 0.25s
                    conflict = False
                    for g1, cam1, s1, e1 in spans_by_id.get(larger, ()):
                        for g2, cam2, s2, e2 in spans_by_id.get(smaller, ()):
                            if g1 == g2 and cam1 == cam2 and min(e1, e2) - max(s1, s2) >= 0.25:
                                conflict = True
                                break
                        if conflict:
                            break
                    if conflict:
                        continue
                    seen_pairs.add(pair_key)
                    suggestions.append(
                        {
                            "kind": "face",
                            "target_identity_id": larger,
                            "target_label": meta[larger]["label"],
                            "target_groups": len(groups_by_identity[larger]),
                            "source_identity_id": smaller,
                            "source_label": meta[smaller]["label"],
                            "source_groups": len(groups_by_identity[smaller]),
                            "shared_groups": len(groups_by_identity[larger] & groups_by_identity[smaller]),
                            "containment": round(sim, 3),
                            "reason": "visual_similarity",
                            "similarity": round(sim, 3),
                        }
                    )

        suggestions.sort(key=lambda item: (-item["shared_groups"], -float(item.get("similarity", 0) or 0), item["target_identity_id"]))
        return suggestions[:limit]

    def merge(
        self,
        target_identity_id: str,
        source_identity_ids: Sequence[str],
    ) -> dict[str, Any]:
        target = str(target_identity_id or "").strip()
        sources = [
            str(value).strip()
            for value in source_identity_ids
            if str(value).strip() and str(value).strip() != target
        ]
        sources = list(dict.fromkeys(sources))
        if not target or not sources:
            raise ValueError("合并需要一个目标身份和至少一个来源身份")
        with self.database.connection() as connection:
            target_row = connection.execute(
                "SELECT kind FROM identities WHERE project_id=? AND identity_id=?",
                (self.project_id, target),
            ).fetchone()
            if target_row is None:
                raise KeyError(target)
            kind = str(target_row["kind"])
            placeholders = ",".join("?" for _ in sources)
            rows = connection.execute(
                f"""
                SELECT identity_id, kind FROM identities
                WHERE project_id=? AND identity_id IN ({placeholders})
                """,
                (self.project_id, *sources),
            ).fetchall()
            found = {str(row["identity_id"]): str(row["kind"]) for row in rows}
            missing = [value for value in sources if value not in found]
            if missing:
                raise KeyError(",".join(missing))
            if any(found[value] != kind for value in sources):
                raise ValueError("只能合并同一种身份类型")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                f"""
                UPDATE identity_observations
                SET identity_id=?
                WHERE project_id=? AND identity_id IN ({placeholders})
                """,
                (target, self.project_id, *sources),
            )
            connection.execute(
                f"""
                DELETE FROM identities
                WHERE project_id=? AND identity_id IN ({placeholders})
                """,
                (self.project_id, *sources),
            )
            connection.execute(
                "UPDATE identities SET updated_at=? WHERE project_id=? AND identity_id=?",
                (_now(), self.project_id, target),
            )
            connection.commit()
        result = self.get(target)
        self._refresh_mapping_rescue()
        return result

    def detach_take(self, identity_id: str, group_id: str) -> dict[str, Any]:
        """Split all observations for a single Take out of an identity into a new unconfirmed candidate."""
        import uuid

        source_id = str(identity_id or "").strip()
        target_group = str(group_id or "").strip()
        if not source_id or not target_group:
            raise ValueError("拆出 Take 需要 identity_id 和 group_id")
        with self.database.connection() as connection:
            id_row = connection.execute(
                "SELECT kind FROM identities WHERE project_id=? AND identity_id=?",
                (self.project_id, source_id),
            ).fetchone()
            if id_row is None:
                raise KeyError(source_id)
            kind = str(id_row["kind"] or "face")
            group_rows = connection.execute(
                """
                SELECT DISTINCT group_id FROM identity_observations
                WHERE project_id=? AND identity_id=?
                """,
                (self.project_id, source_id),
            ).fetchall()
            groups = {str(r["group_id"] or "") for r in group_rows if str(r["group_id"] or "")}
            if target_group not in groups:
                raise KeyError(target_group)
            if len(groups) <= 1:
                raise ValueError("该人物只包含这 1 个 Take，无需拆出")
            count_row = connection.execute(
                "SELECT COUNT(*) FROM identities WHERE project_id=? AND kind=?",
                (self.project_id, kind),
            ).fetchone()
            next_num = int(count_row[0] or 0) + 1 if count_row else 1
            new_id = f"{kind}_split_{uuid.uuid4().hex[:12]}"
            new_label = ("人物候选 " if kind == "face" else "声音候选 ") + f"{next_num:02d}"
            now = _now()
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO identities(identity_id, project_id, kind, label, role_name, metadata_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, '', ?, ?, ?)
                """,
                (
                    new_id,
                    self.project_id,
                    kind,
                    new_label,
                    json.dumps({"auto_cluster": True, "detached_from": source_id}, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE identity_observations
                SET identity_id=?
                WHERE project_id=? AND identity_id=? AND group_id=?
                """,
                (new_id, self.project_id, source_id, target_group),
            )
            connection.execute(
                "UPDATE identities SET updated_at=? WHERE project_id=? AND identity_id=?",
                (now, self.project_id, source_id),
            )
            connection.commit()
        source_updated = self.get(source_id)
        detached_row = self.get(new_id)
        self._refresh_mapping_rescue()
        return {"source_identity": source_updated, "detached_identity": detached_row}

    def group_identities(self, group_id: str) -> dict[str, list[dict[str, Any]]]:
        """Return identity evidence for App use, never raw embeddings."""
        with self.database.connection() as connection:
            rows = connection.execute(
                """
                SELECT o.kind, o.identity_id, o.clip_id, o.confidence, o.start, o.end,
                       o.metadata_json AS obs_meta, i.label, i.role_name, i.metadata_json
                FROM identity_observations AS o
                LEFT JOIN identities AS i
                  ON i.project_id=o.project_id AND i.identity_id=o.identity_id
                WHERE o.project_id=? AND o.group_id=?
                ORDER BY o.kind, o.confidence DESC, o.observation_id
                """,
                (self.project_id, str(group_id)),
            ).fetchall()
        crop_identities = {
            str(row["identity_id"] or "")
            for row in rows
            if str(row["kind"]) == "face" and str(_json_object(row["obs_meta"]).get("face_crop_path", "") or "").strip()
        }
        result: dict[str, list[dict[str, Any]]] = {"face": [], "speaker": []}
        for row in rows:
            kind = str(row["kind"])
            if kind not in result:
                continue
            metadata = _json_object(row["metadata_json"])
            disposition = str(metadata.get("disposition", "active") or "active")
            if disposition == "ignored":
                continue
            identity_id = str(row["identity_id"] or "")
            result[kind].append(
                {
                    "identity_id": identity_id,
                    "clip_id": str(row["clip_id"] or ""),
                    "label": str(row["label"] or ""),
                    "role_name": str(row["role_name"] or ""),
                    "confidence": float(row["confidence"] or 0),
                    "start": float(row["start"] or 0),
                    "end": float(row["end"] or 0),
                    "confirmed": bool(metadata.get("human_confirmed")),
                    "disposition": disposition,
                    "portrait_available": bool(kind == "face" and identity_id and identity_id in crop_identities),
                }
            )
        return result

    def identities_by_group(self) -> dict[str, dict[str, list[dict[str, Any]]]]:
        """Bulk variant of :meth:`group_identities`: one query for the whole
        project. Read models that need evidence for every take must consume
        this — per-group calls open one SQLite connection per take, which is
        the dominant cost of refreshing a 1500-take review payload."""
        with self.database.connection() as connection:
            rows = connection.execute(
                """
                SELECT o.group_id, o.kind, o.identity_id, o.clip_id, o.confidence, o.start, o.end,
                       o.metadata_json AS obs_meta, i.label, i.role_name, i.metadata_json
                FROM identity_observations AS o
                LEFT JOIN identities AS i
                  ON i.project_id=o.project_id AND i.identity_id=o.identity_id
                WHERE o.project_id=?
                ORDER BY o.group_id, o.kind, o.confidence DESC, o.observation_id
                """,
                (self.project_id,),
            ).fetchall()
        crop_identities = {
            str(row["identity_id"] or "")
            for row in rows
            if str(row["kind"]) == "face" and str(_json_object(row["obs_meta"]).get("face_crop_path", "") or "").strip()
        }
        grouped: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for row in rows:
            kind = str(row["kind"])
            if kind not in {"face", "speaker"}:
                continue
            group_id = str(row["group_id"] or "")
            metadata = _json_object(row["metadata_json"])
            disposition = str(metadata.get("disposition", "active") or "active")
            if disposition == "ignored":
                continue
            identity_id = str(row["identity_id"] or "")
            bucket = grouped.setdefault(group_id, {"face": [], "speaker": []})
            bucket[kind].append(
                {
                    "identity_id": identity_id,
                    "clip_id": str(row["clip_id"] or ""),
                    "label": str(row["label"] or ""),
                    "role_name": str(row["role_name"] or ""),
                    "confidence": float(row["confidence"] or 0),
                    "start": float(row["start"] or 0),
                    "end": float(row["end"] or 0),
                    "confirmed": bool(metadata.get("human_confirmed")),
                    "disposition": disposition,
                    "portrait_available": bool(kind == "face" and identity_id and identity_id in crop_identities),
                }
            )
        return grouped
